// tracker.c -- knows how large every folder is, by following file operations.
//
// Reads the folders once and is told by the kernel about every change after
// that, so a total is there the moment somebody asks.  README.md, beside this
// file, says how to talk to it and what it cannot do.  drives.c, a part of this
// program, runs one such process for each drive.
//
//   ./build.sh show-folder-size-tracker
//
// WHAT IT REMEMBERS
//
// Folders only: 40 bytes each, 10 more to find them, and the name.  When
// something changes in a folder, that folder alone is read again, which takes
// some microseconds.  Two things go beyond that:
//
//   * The inode numbers of the files, 1 to 2 bytes each, because a write
//     through one name of a hard-linked file has to be found at the others.
//   * A table of the files of folders that are large, or busy just now, so
//     that these are not read again and again.  See "file tables".
//
// HOW IT STAYS RIGHT
//
// By three rules: an event is a reason to look and never a fact; a folder is
// watched before it is listed; a path is only believed after checking the inode
// number it leads to.  A folder is recognised by its watch number wherever it
// went.
//
// SAFETY
//
// Reads folders and file details, never the contents of a file.  Writes
// nothing but its socket.  Requests can only ask.

#define _GNU_SOURCE
#define _FILE_OFFSET_BITS 64    // files over 2 GB, on 32-bit processors as well
#define _TIME_BITS 64
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <malloc.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t i64;

// strtoul() and its like need glibc 2.38 or later if this is compiled there.
static u64 number(const char **at)
{
    u64 value = 0;
    while (**at >= '0' && **at <= '9')
        value = value * 10 + (u64)(*(*at)++ - '0');
    return value;
}

static u32 option_number(const char *text)
{
    const char *at = text;
    u64 value = number(&at);
    if (*at || at == text || value > UINT32_MAX) {
        fprintf(stderr, "not a number: %s\n", text);
        exit(2);
    }
    return (u32)value;
}

// --- tuning ------------------------------------------------------------------

// After a round of looking, rest this long before the next one: a file that is
// written to a thousand times a second is looked at ten times a second.  The
// first change after a quiet spell never waits.  If a round was expensive the
// rest is longer, so that at most a tenth of one processor goes into it.
#define INTERVAL_S 0.1
#define INTERVAL_MOST_S 2.0
#define INTERVAL_COST_FACTOR 9
// Somebody who asks does not have to wait for that, as long as no more than
// about a quarter of one processor goes into it, and for no longer than this.
#define ASKED_COST_FACTOR 3
#define ASKED_S 0.025
// The kernel holds 16384 unread events and drops the rest, which costs a full
// scan.  So they are fetched during the rest as well: whenever about this many
// should have come in, going by how many it were last time.
#define DRAIN_EVENTS 3000
#define DRAIN_S 0.05
#define DRAIN_LEAST_S 0.002
#define SLICE_S 0.05            // work this long before seeing to requests
#define RETRY_S 0.05            // look again at a path that did not match
#define STALE_S 1.0             // no event explained it: look above it
#define LIMBO_S 1.0             // a folder that left and has not turned up
#define ROOT_RETRY_S 5.0        // the followed folder itself is missing
#define LINKS_COST_FACTOR 10    // rest after searching for other names
#define RECHECK_S 30.0          // read folders without a watch again
#define RECHECK_COST_FACTOR 20
// Some time after work was done, give back the memory that only the work needed,
// if it is worth it.  Once: with nothing to do, nothing wakes this program.
#define TIDY_S 10.0
#define TIDY_BYTES 65536
#define WATCH_SHARE 2           // use at most 1/2 of the watches there are
// Each watch keeps about 1300 bytes in the kernel that cannot be swapped out.
// Use no more than 1/50 of the memory for that.
#define WATCH_BYTES 1300
#define MEMORY_SHARE 50
// Folders with this many files always have a table.  Those with fewer get one
// when something changes in them, and lose it again when the tables of other
// small ones need the room.
#define TABLE_ALWAYS 1024
#define TABLE_LEAST 32
#define TABLES_BYTES (256 * 1024)

#define MAX_REQUEST 65536
#define MAX_CLIENTS 32
#define MAX_ROWS 4096           // folders that one client is told about
#define TELL_S 0.25             // and no more often than this

// --- small things --------------------------------------------------------------

static double now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

static void die(const char *format, ...)
{
    va_list list;
    va_start(list, format);
    vfprintf(stderr, format, list);
    va_end(list);
    fputc('\n', stderr);
    exit(1);
}

static void *resize(void *old, size_t size)
{
    void *new = realloc(old, size);
    if (!new && size)
        die("out of memory");
    return new;
}

// A growing array: VEC(type) v; then v.p[0 .. v.n - 1].
#define VEC(type) struct { type *p; u32 n, cap; }
#define ROOM(v, more) do {                                                  \
        if ((u64)(v).n + (more) > (v).cap) {                                \
            u64 want_ = ((u64)(v).n + (more)) * 3 / 2 + 8;                  \
            if (want_ > UINT32_MAX)                                         \
                die("too much at once");                                    \
            (v).p = resize((v).p, want_ * sizeof *(v).p);                   \
            (v).cap = (u32)want_;                                           \
        }                                                                   \
    } while (0)
#define PUSH(v, ...) do { ROOM(v, 1); (v).p[(v).n++] = __VA_ARGS__; } while (0)
// Empty it, and give the memory back if it was an unusual amount.
#define EMPTY(v) do {                                                       \
        (v).n = 0;                                                          \
        if ((v).cap * sizeof *(v).p > 65536) {                              \
            free((v).p);                                                    \
            (v).p = NULL;                                                   \
            (v).cap = 0;                                                    \
        }                                                                   \
    } while (0)

#define FREE(v) do {                                                        \
        free((v).p);                                                        \
        (v).p = NULL;                                                       \
        (v).n = (v).cap = 0;                                                \
    } while (0)
#define BYTES(v) ((v).cap * sizeof *(v).p)

// Large arrays live in pages of their own.  Growing them moves the pages
// instead of copying, and pages that were never touched take no memory.
static void *pages(void *old, size_t old_size, size_t size)
{
    void *new;
    old_size = (old_size + 4095) & ~4095ul;
    size = (size + 4095) & ~4095ul;
    if (old_size == size)
        return old;
    if (!size) {
        munmap(old, old_size);
        return NULL;
    }
    new = old ? mremap(old, old_size, size, MREMAP_MAYMOVE)
              : mmap(NULL, size, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (new == MAP_FAILED)
        die("out of memory");
    return new;
}

static u64 seed[2];             // so that nobody can prepare collisions

static inline u64 mum(u64 a, u64 b)
{
#ifdef __SIZEOF_INT128__
    unsigned __int128 product = (unsigned __int128)a * b;
    return (u64)product ^ (u64)(product >> 64);
#else                                   // 32-bit processors: other numbers, as
    u64 one = (a ^ b >> 32) * (b | 1);  // good for this, and nobody keeps them
    u64 two = (b ^ a >> 32) * (a | 1);
    return one ^ (two >> 32 | two << 32) ^ one >> 29;
#endif
}

// In the manner of wyhash.
static u64 hash_bytes(const char *text, size_t size, u64 more)
{
    u64 state = mum(more ^ seed[0], 0xa0761d6478bd642full), a = 0, b = 0;
    size_t left = size;
    while (left > 16) {
        memcpy(&a, text, 8);
        memcpy(&b, text + 8, 8);
        state = mum(a ^ seed[1], b ^ state);
        text += 16;
        left -= 16;
    }
    a = b = 0;
    memcpy(&a, text, left > 8 ? 8 : left);
    if (left > 8)
        memcpy(&b, text + 8, left - 8);
    state = mum(a ^ seed[1], b ^ state);
    return mum(state ^ size, 0xe7037ed1a0b428dbull ^ seed[0]);
}

static inline u32 mix(u32 value)
{
    return (u32)(((u64)value * 0x9e3779b97f4a7c15ull ^ seed[0]) *
                 0xff51afd7ed558ccdull >> 32);
}

// Inode numbers are kept in 32 bits.  On ext4 they fit.  Elsewhere two may
// come out the same, one time in four billion for any two of them.
static inline u32 fold(u64 ino)
{
    return (u32)ino ^ (u32)(ino >> 32) * 0x9e3779b1u;
}

// --- folders -------------------------------------------------------------------

typedef u32 id;                 // an index into N; 0 is none
#define ROOT 1u

struct node {
    u64 total;                  // of everything below
    u32 ino;                    // fold()ed
    int wd;                     // the watch number, or -1
    id parent, child, next, prev;
    u32 text;                   // where its name is, see "names"
    u32 flags;
};

enum { NEW, OK, UNREAD, UNSEARCHABLE, LEFT_OUT };      // states
enum { NOTHING, READ, READ_ALL };                   // what is to be done
#define STATE 7u
#define TODO_SHIFT 3
#define TODO (3u << TODO_SHIFT)
#define BAD (1u << 5)           // something in here could not be read
#define BLIND (1u << 6)         // it has no watch, for lack of them
#define TABLE (1u << 7)
#define PARKED (1u << 8)
#define STALE (1u << 9)
#define LIMBO (1u << 10)
#define SEEN (1u << 11)
#define BAD_BELOW (1u << 12)    // these two only while answering
#define BLIND_BELOW (1u << 13)
#define LIVE (1u << 14)
#define UNSURE (1u << 15)       // listed since the last drain()
#define DISK_SHIFT 16           // the rest says on which disk it is
#define DISKS_MOST 65535u

static struct node *N;
static u32 node_end = 1, node_cap;      // N[1 .. node_end - 1] are in use, or
static id node_free;                    // in this list, linked by .next
static u32 dirs, bad_dirs, blind_dirs, left_dirs;
static u64 files;

static inline unsigned state_of(id n) { return N[n].flags & STATE; }
static inline unsigned todo_of(id n) { return (N[n].flags & TODO) >> TODO_SHIFT; }
static inline void set_todo(id n, unsigned todo)
{
    N[n].flags = (N[n].flags & ~TODO) | todo << TODO_SHIFT;
}

// Which disk a folder is on: an index into `disks`.  One tree is on one disk,
// with one exception: on btrfs each subvolume has a device number of its own,
// without being mounted, and counts its inode numbers from the start again.
struct disk {
    dev_t dev;
    bool numbers_differ;                // see list()
};
static VEC(struct disk) disks;          // [0] is none

static inline u32 disk_of(id n) { return N[n].flags >> DISK_SHIFT; }
static inline void set_disk(id n, u32 disk)
{
    N[n].flags = (N[n].flags & ((1u << DISK_SHIFT) - 1)) | disk << DISK_SHIFT;
}

static u32 disk_number(dev_t dev)       // 0 if there are too many
{
    for (u32 i = disks.n; --i;)
        if (disks.p[i].dev == dev)
            return i;
    if (disks.n > DISKS_MOST)
        return 0;
    PUSH(disks, (struct disk){ .dev = dev });
    return disks.n - 1;
}

// For those who want to be told about changes: did any total change, did any
// folder come, go or move, and did any become readable, followed or left out?
static bool totals_changed;
static u32 places_changed = 1, marks_changed = 1;

static void add_up(id n, u64 more)      // or less, modulo 2^64
{
    totals_changed |= more != 0;
    if (more)
        for (; n; n = N[n].parent)
            N[n].total += more;
}

// The folders that are BAD or LEFT_OUT, to find those below a certain one
// without walking through all that is there.  May hold others as well.
#define MARKED_MOST 4096u
static VEC(id) marked;

static inline bool is_marked(id n)
{
    return (N[n].flags & (LIVE | BAD)) == (LIVE | BAD)
        || (N[n].flags & (LIVE | STATE)) == (LIVE | LEFT_OUT);
}

static void mark(id n)
{
    marks_changed++;
    if (!is_marked(n) || marked.n > MARKED_MOST)
        return;
    for (u32 i = marked.n; i--;) {
        if (marked.p[i] == n)
            return;
        if (!is_marked(marked.p[i]))
            marked.p[i] = marked.p[--marked.n];
    }
    PUSH(marked, n);
}

static id path_top(id n)
{
    while (N[n].parent)
        n = N[n].parent;
    return n;
}

static bool is_above(id upper, id lower)
{
    for (; lower; lower = N[lower].parent)
        if (lower == upper)
            return true;
    return false;
}

// --- names ---------------------------------------------------------------------
//
// One long text.  For each folder: its name, a zero, and a list that says which
// files are in it, by inode number (see "lists of inode numbers").  Records are
// replaced by writing a new one at the end; once a fifth is waste, the text is
// written anew.

static char *T;
static u32 text_end = 1, text_cap, text_waste;

static inline const char *name_of(id n) { return T + N[n].text; }

static inline u8 *put_number(u8 *to, u32 value)
{
    while (value > 127) {
        *to++ = (u8)(value | 128);
        value >>= 7;
    }
    *to++ = (u8)value;
    return to;
}

static inline const u8 *get_number(const u8 *from, u32 *value)
{
    u32 got = 0, shift = 0;
    while (*from & 128) {
        got |= (u32)(*from++ & 127) << shift;
        shift += 7;
    }
    *value = got | (u32)*from++ << shift;
    return from;
}

static const u8 *list_of(id n)
{
    const char *name = name_of(n);
    return (const u8 *)name + strlen(name) + 1;
}

static u32 list_size(const u8 *list)
{
    const u8 *at;
    u32 count, step;
    at = get_number(list, &count);
    if (count) {
        at = get_number(at, &step);     // any number, even what looks like 0
        do
            at = get_number(at, &step);
        while (step);
    }
    return (u32)(at - list);
}

static u32 record_size(id n)
{
    const u8 *list = list_of(n);
    return (u32)((const char *)list - name_of(n)) + list_size(list);
}

static void text_room(u32 more)
{
    if ((u64)text_end + more > text_cap) {
        u64 want = ((u64)text_end + more) * 5 / 4 + 65536;
        if (want > UINT32_MAX)
            die("too many names");
        T = pages(T, text_cap, want);
        text_cap = (u32)want;
    }
}

static void text_compact(void)
{
    u32 cap = text_end - text_waste + 4096, end = 1;
    char *new = pages(NULL, 0, cap);
    for (id n = 1; n < node_end; n++)
        if (N[n].flags & LIVE) {
            u32 size = record_size(n);
            memcpy(new + end, name_of(n), size);
            N[n].text = end;
            end += size;
        }
    pages(T, text_cap, 0);
    T = new;
    text_cap = cap;
    text_end = end;
    text_waste = 0;
}

// Give `n` this name and this list.  Neither may be part of T.
static void set_text(id n, const char *name, const u8 *list, u32 size)
{
    u32 length = (u32)strlen(name) + 1;
    text_room(length + size);
    if (N[n].text)
        text_waste += record_size(n);
    memcpy(T + text_end, name, length);
    memcpy(T + text_end + length, list, size);
    N[n].text = text_end;
    text_end += length + size;
}

static void set_list(id n, const u8 *list, u32 size)
{
    char name[NAME_MAX + 1];
    const u8 *old = list_of(n);
    u32 old_size = list_size(old);
    if (size <= old_size) {             // most often it is the same
        if (memcmp(old, list, size))
            memcpy((u8 *)old, list, size);
        text_waste += old_size - size;
        return;
    }
    memcpy(name, name_of(n), (size_t)((const char *)old - name_of(n)));
    set_text(n, name, list, size);
}

// --- finding folders -----------------------------------------------------------
//
// Two sets of ids: by watch number, and by parent and name.  Open addressing;
// what an entry is filed under is read from its node.

struct set {
    id *slot;
    u32 cap, count;
    bool by_name;
};
static struct set by_wd, by_name = { .by_name = true };

static inline u32 name_hash(id parent, const char *name)
{
    return (u32)hash_bytes(name, strlen(name), parent);
}

static inline u32 home(const struct set *s, id n)
{
    u32 hash = s->by_name ? name_hash(N[n].parent, name_of(n))
                          : mix((u32)N[n].wd);
    return (u32)((u64)hash * s->cap >> 32);
}

static void set_put(struct set *s, id n)
{
    u32 i = home(s, n);
    while (s->slot[i])
        if (++i == s->cap)
            i = 0;
    s->slot[i] = n;
}

static void set_size(struct set *s, u32 cap)
{
    id *old = s->slot;
    u32 old_cap = s->cap;
    s->slot = pages(NULL, 0, (size_t)cap * sizeof(id));
    s->cap = cap;
    for (u32 i = 0; i < old_cap; i++)
        if (old[i])
            set_put(s, old[i]);
    if (old)
        pages(old, (size_t)old_cap * sizeof(id), 0);
}

static void set_add(struct set *s, id n)
{
    if ((u64)(s->count + 1) * 7 > (u64)s->cap * 6)
        set_size(s, s->cap + s->cap / 2 + 1024);
    s->count++;
    set_put(s, n);
}

static void set_remove(struct set *s, id n)
{
    if (!s->cap)
        return;
    u32 i = home(s, n), j;
    while (s->slot[i] != n) {
        if (!s->slot[i])
            return;
        if (++i == s->cap)
            i = 0;
    }
    s->count--;
    // Close the gap, so that nothing after it becomes unreachable.
    for (j = i;;) {
        if (++j == s->cap)
            j = 0;
        if (!s->slot[j])
            break;
        u32 k = home(s, s->slot[j]);
        if (i <= j ? i < k && k <= j : i < k || k <= j)
            continue;
        s->slot[i] = s->slot[j];
        i = j;
    }
    s->slot[i] = 0;
}

static id find_wd(int wd)
{
    if (!by_wd.count)
        return 0;
    u32 i = (u32)((u64)mix((u32)wd) * by_wd.cap >> 32);
    for (id n; (n = by_wd.slot[i]);) {
        if (N[n].wd == wd)
            return n;
        if (++i == by_wd.cap)
            i = 0;
    }
    return 0;
}

static id find_child(id parent, const char *name)
{
    if (!N[parent].child)
        return 0;
    u32 i = (u32)((u64)name_hash(parent, name) * by_name.cap >> 32);
    for (id n; (n = by_name.slot[i]);) {
        if (N[n].parent == parent && !strcmp(name_of(n), name))
            return n;
        if (++i == by_name.cap)
            i = 0;
    }
    return 0;
}

// --- a map from one number to another --------------------------------------------

struct map {
    u32 *key, *value;                   // key 0 is empty
    u32 cap, count;                     // cap is a power of two
};

static u32 *map_get(const struct map *m, u32 key)
{
    if (!m->count)
        return NULL;
    for (u32 i = mix(key) & (m->cap - 1); m->key[i]; i = (i + 1) & (m->cap - 1))
        if (m->key[i] == key)
            return &m->value[i];
    return NULL;
}

static void map_set(struct map *m, u32 key, u32 value)
{
    u32 *old = map_get(m, key);
    if (old) {
        *old = value;
        return;
    }
    if (m->count * 4 >= m->cap * 3) {
        struct map more = { .cap = m->cap ? m->cap * 2 : 64 };
        more.key = calloc(more.cap, sizeof(u32));
        more.value = resize(NULL, more.cap * sizeof(u32));
        if (!more.key)
            die("out of memory");
        for (u32 i = 0; i < m->cap; i++)
            if (m->key[i])
                map_set(&more, m->key[i], m->value[i]);
        free(m->key);
        free(m->value);
        *m = more;
    }
    u32 i = mix(key) & (m->cap - 1);
    while (m->key[i])
        i = (i + 1) & (m->cap - 1);
    m->key[i] = key;
    m->value[i] = value;
    m->count++;
}

static void map_remove(struct map *m, u32 key)
{
    u32 *found = map_get(m, key), mask = m->cap - 1;
    if (!found)
        return;
    u32 i = (u32)(found - m->value);
    m->count--;
    for (u32 j = i;;) {
        j = (j + 1) & mask;
        if (!m->key[j])
            break;
        u32 k = mix(m->key[j]) & mask;
        if (i <= j ? i < k && k <= j : i < k || k <= j)
            continue;
        m->key[i] = m->key[j];
        m->value[i] = m->value[j];
        i = j;
    }
    m->key[i] = 0;
}

static void map_empty(struct map *m)
{
    if (m->cap > 1024) {
        free(m->key);
        free(m->value);
        *m = (struct map){ 0 };
    } else if (m->count) {
        memset(m->key, 0, m->cap * sizeof(u32));
        m->count = 0;
    }
}

// --- the state of the work -------------------------------------------------------

struct entry {                          // a folder
    id dir;
    u32 names, born;
    bool all;                           // read it again, whatever the names
    bool written;                       // see "hard links"
    bool sought;                        // may hold what find_links() wanted
};
struct name { u32 next, entry, bits, text; };       // a name in it
struct batch {
    VEC(struct entry) dirs;
    VEC(struct name) names;                         // [0] is not used
    VEC(char) text;
    VEC(u32) find;                                  // names, by hash
    struct map of;                                  // folder: its entry
};
struct since { id n; double when; };

static struct batch pending, work;      // noted, and being looked at
static u32 work_at;
static VEC(id) to_read;
static u32 to_read_at;
static VEC(id) parked;                  // to be read once their path is known
static VEC(struct since) stale;         // their path has not matched since
static VEC(struct since) limbo;         // they have had no place since

static char root_path[PATH_MAX];
static u64 root_ino;                    // 0 while it was never read
static bool root_lost, events_lost, untidy;
static double root_retry;               // 0, or when to look for it again
static int inotify = -1;
static u32 max_watches;
static double sweeping, due, last_drain, drain_every = DRAIN_S, next_links;
static double next_recheck, recheck_s, rechecking, rechecked_at;
static double round_began;
static double tidy_at;                  // 0 if there was no work since
static bool worked;
static bool elsewhere;                  // the working directory is not /
static VEC(char *) mount_points;        // those below root_path
static VEC(char *) without;             // not to be entered either
static struct {
    u64 events, overflows, rechecks, looked, read, moved, stale, searches;
    double sweeps[17];
    u32 sweep_count;
} stats;

#define GONE (1u << 16)         // the last thing heard was its deletion
#define CHECK (1u << 17)        // look at it, for reasons of our own
#define UNWATCHED (1u << 18)    // the watch of this folder is gone
#define A_FILE_TOO (1u << 19)   // something was heard about a file as well
#define BORN (1u << 20)         // see "new files" at drain()
#define WRITTEN (IN_MODIFY | IN_MOVED_FROM)
#define ARRIVAL (IN_CREATE | IN_MOVED_TO | IN_MOVED_FROM | IN_DELETE |      \
                 CHECK | UNWATCHED)
#define WATCH_MASK (IN_MODIFY | IN_ATTRIB | IN_MOVED_FROM | IN_MOVED_TO |   \
                    IN_CREATE | IN_DELETE | IN_MOVE_SELF | IN_EXCL_UNLINK)

static void queue(id n, unsigned todo)
{
    if (todo_of(n) == NOTHING)
        PUSH(to_read, n);
    if (todo > todo_of(n))
        set_todo(n, todo);
}

static struct entry *batch_entry(struct batch *b, id n)
{
    u32 *at = map_get(&b->of, n);
    if (at)
        return &b->dirs.p[*at];
    map_set(&b->of, n, b->dirs.n);
    PUSH(b->dirs, (struct entry){ .dir = n });
    return &b->dirs.p[b->dirs.n - 1];
}

static void batch_empty(struct batch *b)
{
    EMPTY(b->dirs);
    EMPTY(b->names);
    EMPTY(b->text);
    if (b->find.cap > 1024)
        EMPTY(b->find);
    else if (b->find.n)
        memset(b->find.p, 0, b->find.n * sizeof(u32));
    map_empty(&b->of);
}

static void find_put(struct batch *b, u32 hash, u32 number)
{
    u32 mask = b->find.n - 1, i = hash & mask;
    while (b->find.p[i])
        i = (i + 1) & mask;
    b->find.p[i] = number;
}

static struct name *batch_find(struct batch *b, id n, const char *name)
{
    u32 *entry = map_get(&b->of, n);
    if (entry && b->find.n)
        for (u32 i = name_hash(n, name) & (b->find.n - 1); b->find.p[i];
                i = (i + 1) & (b->find.n - 1)) {
            struct name *old = &b->names.p[b->find.p[i]];
            if (old->entry == *entry && !strcmp(b->text.p + old->text, name))
                return old;
        }
    return NULL;
}

// Note that `name` in the folder `n` has to be looked at.  If it is `again`,
// after having had to wait, what was heard since then counts more.
static void batch_name_(struct batch *b, id n, const char *name, u32 bits,
                        bool again)
{
    u32 entry = (u32)(batch_entry(b, n) - b->dirs.p);
    u32 hash = name_hash(n, name), length = (u32)strlen(name) + 1;
    struct name *old = batch_find(b, n, name);
    if (old) {
        // Whether it was born here is for the first to say.
        old->bits = again
            ? ((old->bits | (bits & ~GONE)) & ~BORN) | (bits & BORN)
            : (old->bits & ~GONE) | (bits & ~BORN);
        return;
    }
    if (!b->names.n)
        PUSH(b->names, (struct name){ 0 });
    if (b->names.n * 2 >= b->find.n) {
        u32 size = b->find.n ? b->find.n * 2 : 64;
        b->find.n = 0;
        ROOM(b->find, size);
        memset(b->find.p, 0, size * sizeof(u32));
        b->find.n = size;
        for (u32 i = 1; i < b->names.n; i++) {
            old = &b->names.p[i];
            find_put(b, name_hash(b->dirs.p[old->entry].dir,
                                  b->text.p + old->text), i);
        }
    }
    find_put(b, hash, b->names.n);
    ROOM(b->text, length);
    memcpy(b->text.p + b->text.n, name, length);
    PUSH(b->names, (struct name){ b->dirs.p[entry].names, entry, bits,
                                  b->text.n });
    b->text.n += length;
    b->dirs.p[entry].names = b->names.n - 1;
}

static void batch_name(struct batch *b, id n, const char *name, u32 bits)
{
    batch_name_(b, n, name, bits, false);
}

static void batch_drop(struct batch *b, id n)       // `n` is no more
{
    u32 *at = map_get(&b->of, n);
    if (at) {
        b->dirs.p[*at] = (struct entry){ 0 };
        map_remove(&b->of, n);
    }
}

// --- file tables -----------------------------------------------------------------
//
// The files of one folder: 48 bits of a hash of the name, the size, and the
// inode number, in 16 bytes.  The names are not kept.  A new file whose name
// has the same 48 bits as another in its folder would take the other's place,
// and the total would be wrong until the folder is read again.  With 100,000
// files in a folder that happens to one new file in 2.8 billion.

struct file { u32 name_low, ino, size_low; u16 name_high, size_high; };
struct table {
    id dir;
    u32 count, cap;
    u64 used;                           // when, in rounds
    struct file *file;
};
#define NO_FILE 0xffffffffffffull       // as a size: this place is empty

static VEC(struct table) tables;
static struct map table_of;
static size_t table_bytes;              // of those that may be dropped
static u64 rounds;

static inline u64 size_of(const struct file *f)
{
    return (u64)f->size_high << 32 | f->size_low;
}

static inline void set_file_size(struct file *f, u64 size)
{
    f->size_low = (u32)size;
    f->size_high = (u16)(size >> 32);
}

struct link {                           // see "hard links"
    u64 ino;                            // 0 is empty
    // The lower bits of the size will do to see that it changed, and a file
    // with more than 60 names may be searched for once too often.
    u64 size : 42, unseen : 6, disk : 16;
};
#define SIZE_BITS 0x3ffffffffffull
#define UNSEEN_MOST 63u
static u32 link_count;
static struct link *link_find_low(u32 disk, u32 low);

static struct table *table_find(id n)
{
    return N[n].flags & TABLE ? &tables.p[*map_get(&table_of, n)] : NULL;
}

static struct file *table_place(struct table *t, u64 hash)
{
    u32 low = (u32)hash;
    u16 high = (u16)(hash >> 32);
    u32 i = (u32)((u64)mix(low) * t->cap >> 32);
    for (;; i = i + 1 == t->cap ? 0 : i + 1) {
        struct file *f = &t->file[i];
        if (size_of(f) == NO_FILE
                || (f->name_low == low && f->name_high == high))
            return f;
    }
}

static struct file *table_new(u32 cap)
{
    struct file *file = resize(NULL, (size_t)cap * sizeof *file);
    memset(file, 0xff, (size_t)cap * sizeof *file);
    return file;
}

static void table_grow(struct table *t)
{
    struct table more = *t;
    more.cap = t->count + t->count / 4 + 16;
    more.file = table_new(more.cap);
    for (u32 i = 0; i < t->cap; i++)
        if (size_of(&t->file[i]) != NO_FILE)
            *table_place(&more, (u64)t->file[i].name_high << 32 |
                         t->file[i].name_low) = t->file[i];
    free(t->file);
    *t = more;
}

static void table_take_out(struct table *t, struct file *f)
{
    u32 i = (u32)(f - t->file);
    t->count--;
    for (u32 j = i;;) {
        if (++j == t->cap)
            j = 0;
        if (size_of(&t->file[j]) == NO_FILE)
            break;
        u32 k = (u32)((u64)mix(t->file[j].name_low) * t->cap >> 32);
        if (i <= j ? i < k && k <= j : i < k || k <= j)
            continue;
        t->file[i] = t->file[j];
        i = j;
    }
    memset(&t->file[i], 0xff, sizeof *t->file);
}

static void table_bytes_now(void)
{
    table_bytes = 0;
    for (u32 i = 0; i < tables.n; i++)
        if (tables.p[i].count < TABLE_ALWAYS)
            table_bytes += tables.p[i].cap * sizeof(struct file);
}

// Forget the table of `n`.  Its list of inode numbers has to be written anew.
static void table_drop(id n)
{
    u32 at;
    if (!(N[n].flags & TABLE))
        return;
    at = *map_get(&table_of, n);
    free(tables.p[at].file);
    map_remove(&table_of, n);
    tables.p[at] = tables.p[--tables.n];
    if (at < tables.n)
        map_set(&table_of, tables.p[at].dir, at);
    N[n].flags &= ~TABLE;
}

// --- lists of inode numbers --------------------------------------------------------

static int by_u32(const void *a, const void *b)
{
    u32 x = *(const u32 *)a, y = *(const u32 *)b;
    return (x > y) - (x < y);
}

static void sort_numbers(u32 *number, u32 count)
{
    if (count > 1)
        qsort(number, count, sizeof *number, by_u32);
}

// What a folder remembers of its files: how many there are, and enough of their
// inode numbers to find the folders that hold a certain file.  Finding one too
// many does no harm, it is only read once more.  So the numbers are divided by
// 64: files that were made together have the same one then, and it is written
// once.  In a folder with a file that is known to have several names they are
// exact, because there it must be noticed when one is gone.
//
//     count * 2 + exact, number, step, step ... 0
//
// The steps are never 0, as no number is written twice.

#define ROUGH 6
static VEC(u8) coded;

// `ino` in ascending order, which is not needed but makes it short.
static void encode(id n, const u32 *ino, u32 count, u32 file_number,
                   bool exact)
{
    u8 *to;
    u32 shift = exact ? 0 : ROUGH, last = N[n].ino >> shift, seen = 0;
    coded.n = 0;
    ROOM(coded, 11 + 5 * (u64)count);
    if (file_number > UINT32_MAX / 2)
        die("too many files in one folder");
    to = put_number(coded.p, file_number * 2 + exact);
    for (u32 i = 0; i < count; i++) {
        u32 value = ino[i] >> shift, step = value - last;
        if (seen++) {
            if (!step)
                continue;
        } else {
            // It may be on either side of the folder's own: 0, -1, 1, -2 ...
            // One more, so that it is not 0.  All 33 bits of it are needed.
            u64 first = (u64)(step << 1 ^ (step >> 31 ? ~0u : 0)) + 1;
            while (first > 127) {
                *to++ = (u8)(first | 128);
                first >>= 7;
            }
            step = (u32)first;
        }
        to = put_number(to, step);
        last = value;
    }
    if (count)
        *to++ = 0;
    coded.n = (u32)(to - coded.p);
}

static VEC(u32) old_inos;

// Into old_inos, from wherever they are.  Returns by how much to shift a number
// before looking for it there.
static u32 decode(id n)
{
    struct table *t = table_find(n);
    old_inos.n = 0;
    if (t) {
        ROOM(old_inos, t->count);
        for (u32 i = 0; i < t->cap; i++)
            if (size_of(&t->file[i]) != NO_FILE)
                old_inos.p[old_inos.n++] = t->file[i].ino;
        return 0;
    }
    u32 count, step, shift;
    const u8 *at = get_number(list_of(n), &count);
    shift = count & 1 ? 0 : ROUGH;
    if (count >> 1) {
        u32 last = N[n].ino >> shift;
        at = get_number(at, &step);
        step--;                         // 2^32 was cut off to 0: right again
        last += (step >> 1) ^ (step & 1 ? ~0u : 0);
        PUSH(old_inos, last);
        for (at = get_number(at, &step); step; at = get_number(at, &step)) {
            last += step;
            PUSH(old_inos, last);
        }
    }
    return shift;
}

static u32 file_count(id n)
{
    struct table *t = table_find(n);
    u32 count;
    if (t)
        return t->count;
    get_number(list_of(n), &count);
    return count >> 1;
}

static bool may_hold_links(id n)        // that are known as such
{
    u32 count;
    if (N[n].flags & TABLE)
        return true;
    get_number(list_of(n), &count);
    return count & 1;
}

static void tables_make_room(size_t limit)
{
    table_bytes_now();
    while (table_bytes > limit) {
        struct table *oldest = NULL;
        for (u32 i = 0; i < tables.n; i++)
            if (tables.p[i].count < TABLE_ALWAYS
                    && (!oldest || tables.p[i].used < oldest->used))
                oldest = &tables.p[i];
        id n = oldest->dir;
        bool exact = false;
        decode(n);
        sort_numbers(old_inos.p, old_inos.n);
        for (u32 i = 0; link_count && !exact && i < old_inos.n; i++)
            exact = link_find_low(disk_of(n), old_inos.p[i]);
        encode(n, old_inos.p, old_inos.n, old_inos.n, exact);
        table_drop(n);
        set_list(n, coded.p, coded.n);
        table_bytes_now();
    }
}

// --- hard links --------------------------------------------------------------------
//
// inotify names the file name that was used and is silent about the others.
// So the size of every file with several names is remembered.  If it changes,
// all folders that hold its inode number are read again.
//
// The same if a name is gone, and its folder perhaps with it, because the file
// may have been written to through that name before.  But only if something was
// written in that folder, or was moved away to be written elsewhere: deleting
// alone changes no size.  Otherwise deleting a project whose 30,000 files are
// links to a store would mean to read the store again and again.

static struct link *links;
static u32 link_cap;                    // a power of two
static VEC(u64) wanted;                 // key_of() what to search for
static u64 loose;                       // names gone since the last cleaning

static inline u64 key_of(u32 disk, u32 low) { return (u64)disk << 32 | low; }

static inline u32 link_home(u32 disk, u32 low)
{
    return mix(low ^ disk * 0x85ebca6bu) & (link_cap - 1);
}

static struct link *link_find(u32 disk, u64 ino)
{
    if (!link_count)
        return NULL;
    for (u32 i = link_home(disk, fold(ino)); links[i].ino;
            i = (i + 1) & (link_cap - 1))
        if (links[i].ino == ino && links[i].disk == disk)
            return &links[i];
    return NULL;
}

static struct link *link_find_low(u32 disk, u32 low)    // by fold(ino)
{
    if (!link_count)
        return NULL;
    for (u32 i = link_home(disk, low); links[i].ino;
            i = (i + 1) & (link_cap - 1))
        if (fold(links[i].ino) == low && links[i].disk == disk)
            return &links[i];
    return NULL;
}

static struct link *link_add(u32 disk, u64 ino)
{
    if (link_count * 4 >= link_cap * 3) {
        struct link *old = links;
        u32 old_cap = link_cap;
        link_cap = old_cap ? old_cap * 2 : 64;
        links = calloc(link_cap, sizeof *links);
        if (!links)
            die("out of memory");
        link_count = 0;
        for (u32 i = 0; i < old_cap; i++)
            if (old[i].ino)
                *link_add(old[i].disk, old[i].ino) = old[i];
        free(old);
    }
    u32 mask = link_cap - 1, i = link_home(disk, fold(ino));
    while (links[i].ino)
        i = (i + 1) & mask;
    link_count++;
    links[i].ino = ino;
    links[i].disk = disk & 0xffff;
    return &links[i];
}

static void link_remove(struct link *l)
{
    u32 i = (u32)(l - links), mask = link_cap - 1;
    link_count--;
    for (u32 j = i;;) {
        j = (j + 1) & mask;
        if (!links[j].ino)
            break;
        u32 k = link_home(links[j].disk, fold(links[j].ino));
        if (i <= j ? i < k && k <= j : i < k || k <= j)
            continue;
        links[i] = links[j];
        i = j;
    }
    links[i].ino = 0;
}

static void links_empty(void)
{
    free(links);
    links = NULL;
    link_cap = link_count = 0;
    loose = 0;
    EMPTY(wanted);
}

// A file was looked at.  Is there reason to look at its other names?
static void link_note(u32 disk, const struct stat *info)
{
    struct link *l;
    u64 size = (u64)info->st_size & SIZE_BITS;
    if (info->st_nlink < 2) {
        if (link_count && (l = link_find(disk, info->st_ino)))
            link_remove(l);
        return;
    }
    l = link_find(disk, info->st_ino);
    if (!l) {
        l = link_add(disk, info->st_ino);
        l->size = size & SIZE_BITS;
        // During a full scan all names should come by.  If some do not, they
        // are outside, or came up before they had company.
        l->unseen = (info->st_nlink > UNSEEN_MOST ? UNSEEN_MOST
                     : (u32)info->st_nlink - 1) & UNSEEN_MOST;
        if (!sweeping)
            PUSH(wanted, key_of(disk, fold(info->st_ino)));
    } else if (l->size != size) {
        l->size = size & SIZE_BITS;
        PUSH(wanted, key_of(disk, fold(info->st_ino)));
    } else if (l->unseen && l->unseen < UNSEEN_MOST) {
        l->unseen--;
    }
}

static void link_gone(u32 disk, u32 low)        // one of the names, perhaps
{
    if (link_count && link_find_low(disk, low))
        PUSH(wanted, key_of(disk, low));
}

static int by_u64(const void *a, const void *b)
{
    u64 x = *(const u64 *)a, y = *(const u64 *)b;
    return (x > y) - (x < y);
}

static void find_links(void)
{
    // A first sieve: most numbers are turned away by a single bit.  [0] is for
    // exact numbers and [1] for rough ones.
    static u8 sieve[2][1024];
    VEC(u64) rough = { 0 };
    u32 count = 0;
    bool *found;
#define BIT(value) ((value) * 0x9e3779b1u >> 19)
#define ROUGHLY(key) key_of((u32)((key) >> 32), (u32)(key) >> ROUGH)
    if (wanted.n > 1)
        qsort(wanted.p, wanted.n, sizeof *wanted.p, by_u64);
    memset(sieve, 0, sizeof sieve);
    for (u32 i = 0; i < wanted.n; i++)
        if (!i || wanted.p[i] != wanted.p[i - 1]) {
            u64 key = wanted.p[i], less = ROUGHLY(key);
            u32 bit = BIT((u32)key);
            sieve[0][bit >> 3] |= (u8)(1u << (bit & 7));
            wanted.p[count++] = key;
            bit = BIT((u32)less);
            sieve[1][bit >> 3] |= (u8)(1u << (bit & 7));
            if (!rough.n || rough.p[rough.n - 1] != less)
                PUSH(rough, less);
        }
    found = calloc(count, 1);
    if (!found)
        die("out of memory");
    for (id n = 1; n < node_end; n++) {
        bool here = false;
        if (!(N[n].flags & LIVE))
            continue;
        u32 shift = decode(n), disk = disk_of(n);
        for (u32 i = 0; i < old_inos.n; i++) {
            u32 bit = BIT(old_inos.p[i]);
            if (!(sieve[!!shift][bit >> 3] >> (bit & 7) & 1))
                continue;
            u64 key = key_of(disk, old_inos.p[i]);
            u64 *hit = bsearch(&key, shift ? rough.p : wanted.p,
                               shift ? rough.n : count, sizeof(u64), by_u64);
            if (!hit)
                continue;
            here = true;
            if (!shift)
                found[hit - wanted.p] = true;
            else
                for (u32 j = 0; j < count; j++) {       // all that it may be
                    if (ROUGHLY(wanted.p[j]) == key)
                        found[j] = true;
                    else if (ROUGHLY(wanted.p[j]) > key)
                        break;
                }
        }
        if (here) {
            struct entry *e = batch_entry(&pending, n);
            e->all = e->sought = true;
        }
    }
    for (u32 i = 0; i < count; i++)
        if (!found[i]) {
            struct link *l = link_find_low((u32)(wanted.p[i] >> 32),
                                           (u32)wanted.p[i]);
            if (l)
                link_remove(l);
        }
    free(found);
    free(rough.p);
    EMPTY(wanted);
    EMPTY(old_inos);
    stats.searches++;
}

static bool noted(id n, bool sought)    // was `n` written in, or sought?
{
    for (int i = 0; i < 2; i++) {
        const struct batch *b = i ? &work : &pending;
        const u32 *at = map_get(&b->of, n);
        if (at && (sought ? b->dirs.p[*at].sought : b->dirs.p[*at].written))
            return true;
    }
    return false;
}

// `n` was just found by find_links(), has not been read again since, and has
// lost names.  Its list is not exact yet, so take all that may be in it.
static void links_gone_roughly(u32 disk)
{
    sort_numbers(old_inos.p, old_inos.n);
    for (u32 i = 0; i < link_cap; i++) {
        u32 ino = fold(links[i].ino), rough = ino >> ROUGH;
        if (links[i].ino && links[i].disk == disk
                && bsearch(&rough, old_inos.p, old_inos.n, sizeof rough, by_u32))
            PUSH(wanted, key_of(disk, ino));
    }
}

// All names in `n` are out of reach.  Every event about them has been read.
static void links_lost(id n)
{
    if (!link_count)
        return;
    if (!noted(n, false)) {
        if (may_hold_links(n))
            loose += file_count(n);
    } else if (!decode(n)) {
        for (u32 i = 0; i < old_inos.n; i++)
            link_gone(disk_of(n), old_inos.p[i]);
    } else if (noted(n, true)) {
        links_gone_roughly(disk_of(n));
    }
}

// Forget files of which no name is left.  To forget one too many does no harm:
// when it is seen again, its other names are searched for.
static void links_clean(void)
{
    struct link *old = links, *l;
    u32 old_cap = link_cap;
    for (u32 i = 0; i < link_cap; i++)
        links[i].unseen = 1;
    for (id n = 1; n < node_end; n++)
        if (N[n].flags & LIVE && may_hold_links(n) && !decode(n))
            for (u32 i = 0; i < old_inos.n; i++)
                if ((l = link_find_low(disk_of(n), old_inos.p[i])))
                    l->unseen = 0;
    links = NULL;                       // and into one of the right size
    links_empty();
    for (u32 i = 0; i < old_cap; i++)
        if (old[i].ino && !old[i].unseen)
            *link_add(old[i].disk, old[i].ino) = old[i];
    free(old);
    EMPTY(old_inos);
}

// --- the tree ------------------------------------------------------------------------

static const u8 no_files[1] = { 0 };

static id node_new(const char *name, u32 ino)
{
    id n = node_free;
    if (n) {
        node_free = N[n].next;
    } else {
        if (node_end >= node_cap) {
            u64 want = (u64)node_cap * 5 / 4 + 1024;
            if (want > UINT32_MAX)
                die("too many folders");
            N = pages(N, (size_t)node_cap * sizeof *N, want * sizeof *N);
            node_cap = (u32)want;
        }
        n = node_end++;
    }
    N[n] = (struct node){ .ino = ino, .wd = -1, .flags = LIVE | NEW };
    set_text(n, name, no_files, 1);
    dirs++;
    return n;
}

static void attach(id n, id parent, const char *name)
{
    N[n].flags &= ~LIMBO;
    if (strcmp(name_of(n), name)) {
        const u8 *list = list_of(n);
        u32 size = list_size(list);
        coded.n = 0;
        ROOM(coded, size);
        memcpy(coded.p, list, size);
        set_text(n, name, coded.p, size);
    }
    N[n].parent = parent;
    N[n].prev = 0;
    N[n].next = N[parent].child;
    if (N[n].next)
        N[N[n].next].prev = n;
    N[parent].child = n;
    set_add(&by_name, n);
    places_changed++;
    add_up(parent, N[n].total);
    for (u32 i = 0; i < parked.n; i++)      // some may be below `n`
        if (N[parked.p[i]].flags & PARKED) {
            N[parked.p[i]].flags &= ~PARKED;
            PUSH(to_read, parked.p[i]);
        }
    parked.n = 0;
}

static void unlink_node(id n)
{
    id parent = N[n].parent;
    places_changed++;
    set_remove(&by_name, n);
    if (N[n].prev)
        N[N[n].prev].next = N[n].next;
    else
        N[parent].child = N[n].next;
    if (N[n].next)
        N[N[n].next].prev = N[n].prev;
    N[n].parent = N[n].next = N[n].prev = 0;
}

// Take it out of the totals, but keep it: it may only have moved.
static void detach(id n)
{
    add_up(N[n].parent, -N[n].total);
    unlink_node(n);
    N[n].flags |= LIMBO;
    PUSH(limbo, (struct since){ n, now() });
}

static void set_flag(id n, u32 flag, u32 *count, bool on)
{
    if (on != !!(N[n].flags & flag)) {
        N[n].flags ^= flag;
        *count += on ? 1 : -1;
    }
}

static void settle(id n, unsigned state, u64 own, bool bad, bool blind)
{
    u64 before = N[n].total;
    u32 was = N[n].flags & (STATE | BAD | BLIND);
    set_flag(n, BAD, &bad_dirs, bad);
    set_flag(n, BLIND, &blind_dirs, blind);
    if (state_of(n) == LEFT_OUT)
        left_dirs--;
    if (state == LEFT_OUT)
        left_dirs++;
    N[n].flags = (N[n].flags & ~STATE) | state;
    for (id child = N[n].child; child; child = N[child].next)
        before -= N[child].total;
    add_up(n, own - before);
    if (was != (N[n].flags & (STATE | BAD | BLIND)))
        mark(n);
}

// Drop `top`, which has no place any more, and everything below.
static void forget(id top)
{
    id n = top;
    for (;;) {
        while (N[n].child)
            n = N[n].child;
        id parent = N[n].parent;
        if (N[n].wd >= 0 && find_wd(N[n].wd) == n) {
            set_remove(&by_wd, n);
            inotify_rm_watch(inotify, N[n].wd);
        }
        if (n != top)
            unlink_node(n);
        links_lost(n);
        files -= file_count(n);
        table_drop(n);
        if (state_of(n) == LEFT_OUT)
            left_dirs--;
        if (is_marked(n) || N[n].flags & BLIND)
            marks_changed++;
        set_flag(n, BAD, &bad_dirs, false);
        set_flag(n, BLIND, &blind_dirs, false);
        if (pending.dirs.n)
            batch_drop(&pending, n);
        if (work.dirs.n)
            batch_drop(&work, n);
        text_waste += record_size(n);
        N[n] = (struct node){ .next = node_free, .wd = -1 };
        node_free = n;
        dirs--;
        if (n == top)
            return;
        n = parent;
    }
}

static void drain(void);

// Nothing in here counts any more, or it cannot be found out.
static void become_empty(id n, unsigned state)
{
    N[n].flags &= ~STALE;
    if (link_count) {
        drain();                        // what was written before it closed?
        links_lost(n);
    }
    for (id child; (child = N[n].child);) {
        detach(child);
        forget(child);
    }
    files -= file_count(n);
    table_drop(n);
    set_list(n, no_files, 1);
    settle(n, state, 0, state == UNREAD, false);
}

// Where `n` is, as far as we know.  0 if it has no place, else the length.
static u32 path_of(id n, char *path)
{
    static VEC(id) chain;
    u32 length;
    chain.n = 0;
    for (; N[n].parent; n = N[n].parent)
        PUSH(chain, n);
    if (n != ROOT)
        return 0;
    length = (u32)strlen(root_path);
    if (length == 1)
        length = 0;
    memcpy(path, root_path, length);
    while (chain.n) {
        const char *name = name_of(chain.p[--chain.n]);
        size_t size = strlen(name);
        if (length + size + 2 > PATH_MAX) {
            // Longer than the kernel takes.  Something it will refuse.
            memset(path, 'x', PATH_MAX);
            path[PATH_MAX] = 0;
            return PATH_MAX;
        }
        path[length++] = '/';
        memcpy(path + length, name, size);
        length += (u32)size;
    }
    if (!length)
        path[length++] = '/';
    path[length] = 0;
    return length;
}

// --- reading events --------------------------------------------------------------------

// Events were lost, and nothing says which.  Read everything again.  Only the
// watches are kept: they are still there, and still report.
static void overflowed(void)
{
    events_lost = false;
    stats.overflows++;
    batch_empty(&pending);
    batch_empty(&work);
    work_at = 0;
    links_empty();
    for (u32 i = 0; i < stale.n; i++)
        N[stale.p[i].n].flags &= ~STALE;
    stale.n = 0;
    if (!sweeping)
        sweeping = now();
    queue(ROOT, READ_ALL);
}

static void self_event(id n, u32 mask)      // about a folder itself
{
    if (mask & IN_IGNORED) {
        // Deleted, or its disk was unmounted.  If the folder above has not
        // said that it is gone, look.
        set_remove(&by_wd, n);
        N[n].wd = -1;
        if (n == ROOT)
            root_lost = true;
        else if (N[n].parent)
            batch_name(&pending, N[n].parent, name_of(n),
                       IN_ISDIR | UNWATCHED);
    } else if (n == ROOT) {
        if (mask & IN_MOVE_SELF)
            root_lost = true;
        else if (mask & IN_ATTRIB)
            queue(n, READ);
    } else if (mask & IN_ATTRIB && N[n].parent && N[N[n].parent].wd < 0) {
        queue(n, READ);     // normally the folder above reports this too
    }
}

// New files.  In a folder without a table a change means to read the folder
// again, as the size that a file had before is not known.  Except if it had
// none: when the first thing heard of a name is that it was created, then it
// was not there before, and its size is simply added.  That is only certain if
// the folder was listed before the file was created, and not at the same time.
// So a folder is UNSURE from the beginning of a listing until all events that
// were waiting at its end have been read.
#define BORN_MOST 64
static VEC(id) unsure;
static id listed_now;                   // 0, or the one that is being listed

static char buffer[65536] __attribute__((aligned(4096)));
static bool buffer_used;                // more than the first page of it

static void drain(void)
{
    ssize_t size;
    int last_wd = -1;
    id n = 0;
    u32 last_events = 0;
    do {
        size = read(inotify, buffer, sizeof buffer);
        buffer_used |= size > 4096;
        for (ssize_t at = 0; at < size;) {
            struct inotify_event *event = (void *)(buffer + at);
            u32 mask = event->mask;
            at += (ssize_t)sizeof *event + event->len;
            last_events++;
            if (mask & IN_ATTRIB && event->len && !(mask & IN_ISDIR))
                continue;               // a file's mode or times: no size
            if (event->wd != last_wd || !event->len) {
                last_wd = event->wd;
                n = find_wd(last_wd);
            }
            if (!n) {
                if (mask & IN_Q_OVERFLOW)
                    events_lost = true;     // acted on between two looks
                continue;               // or a watch that we gave up
            }
            if (!event->len) {
                self_event(n, mask);
                last_wd = -1;
                continue;
            }
            if (mask & IN_DELETE)
                mask |= GONE;
            if (mask & IN_ISDIR) {
                batch_name(&pending, n, event->name, mask);
                continue;
            }
            // Which file it was only matters if there is a table.
            struct entry *e = batch_entry(&pending, n);
            if (mask & WRITTEN)
                e->written = true;
            if (e->all)
                continue;
            mask |= A_FILE_TOO;
            if (!(N[n].flags & TABLE)) {
                struct name *old = batch_find(&pending, n, event->name);
                if (N[n].flags & UNSURE || (old ? !(old->bits & BORN)
                        : !(mask & IN_CREATE) || ++e->born > BORN_MOST)) {
                    e->all = true;
                    continue;
                }
                mask |= BORN;
            }
            batch_name(&pending, n, event->name, mask);
        }
    } while (size > (ssize_t)sizeof buffer / 2);
    for (u32 i = 0; i < unsure.n; i++)
        if (unsure.p[i] != listed_now)
            N[unsure.p[i]].flags &= ~UNSURE;
    unsure.n = 0;
    stats.events += last_events;
    double time = now();
    drain_every = (time - last_drain) * DRAIN_EVENTS / (last_events + 1);
    if (drain_every > DRAIN_S)
        drain_every = DRAIN_S;
    if (drain_every < DRAIN_LEAST_S)
        drain_every = DRAIN_LEAST_S;
    last_drain = time;
}

// --- looking at the disk -----------------------------------------------------------------

enum { WAIT = -2, NOT_READABLE = -3 };

static void mismatch(id n)
{
    // The path leads elsewhere: there is a rename still to be read.  If none
    // turns up, look_above() finds out what happened.
    stats.stale++;
    if (!(N[n].flags & STALE)) {
        N[n].flags |= STALE;
        PUSH(stale, (struct since){ n, now() });
    }
}

static bool same_dir(id n, const struct stat *info)
{
    return info->st_dev == disks.p[disk_of(n)].dev
        && (n == ROOT ? info->st_ino == root_ino
                      : fold(info->st_ino) == N[n].ino);
}

// A btrfs subvolume that is not mounted, but simply there like a folder.  The
// app counts what is in it, so it is followed like one.
#define BTRFS 0x9123683e
#define BTRFS_TOP 256                   // inode number of its first folder

static bool is_btrfs(int fd)
{
    struct statfs info;
    return !fstatfs(fd, &info) && (u32)info.f_type == BTRFS;
}

static bool is_mount_point(const char *path)
{
    for (u32 i = 0; i < mount_points.n; i++)
        if (!strcmp(mount_points.p[i], path))
            return true;
    for (u32 i = 0; i < without.n; i++)
        if (!strcmp(without.p[i], path))
            return true;
    return false;
}

// The folder, open, once it is certain that it is this one.  WAIT if that takes
// more events.  NOT_READABLE if it cannot be read, which is settled then.
static int open_node(id n)
{
    char path[PATH_MAX + 1];
    struct stat info;
    int fd;
    if (!path_of(n, path))
        return WAIT;
    if (mount_points.n + without.n && n != ROOT && is_mount_point(path)) {
        // Known by path, not by device number: a bind mount has the same
        // number, and could even lead back to a folder above it.
        become_empty(n, LEFT_OUT);
        return NOT_READABLE;
    }
    fd = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
              | O_NONBLOCK);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENOTDIR || errno == ELOOP) {
            mismatch(n);
            return WAIT;
        }
        become_empty(n, UNREAD);
        return NOT_READABLE;
    }
    if (fstat(fd, &info))
        memset(&info, 0, sizeof info);
    if (n == ROOT && !root_ino) {
        root_ino = info.st_ino;
        N[n].ino = fold(root_ino);
        set_disk(n, disk_number(info.st_dev));
        if (is_btrfs(fd))
            disks.p[disk_of(n)].numbers_differ = true;
    }
    if (state_of(n) == NEW && n != ROOT && info.st_ino == BTRFS_TOP
            && info.st_dev != disks.p[disk_of(n)].dev && is_btrfs(fd)
            && disk_number(info.st_dev)) {
        set_disk(n, disk_number(info.st_dev));
        disks.p[disk_of(n)].numbers_differ = true;
        N[n].ino = fold(info.st_ino);
    }
    if (same_dir(n, &info)) {
        N[n].flags &= ~STALE;
        return fd;
    }
    close(fd);
    if (info.st_dev != disks.p[disk_of(n)].dev && n != ROOT) {
        become_empty(n, LEFT_OUT);
        return NOT_READABLE;
    }
    mismatch(n);
    return WAIT;
}

// The watch number for an open folder, or -1 if there is none left.  The watch
// has to land on the folder that was checked, not on whatever has its path a
// moment later.  So go there: "." cannot be moved from under our feet.
static int watch(int fd)
{
    int wd;
    if (!fchdir(fd)) {
        elsewhere = true;
        wd = inotify_add_watch(inotify, ".", WATCH_MASK);
    } else {                            // listing allowed, entering not
        char path[32];
        snprintf(path, sizeof path, "/proc/self/fd/%d", fd);
        wd = inotify_add_watch(inotify, path, WATCH_MASK);
    }
    if (wd >= 0 && by_wd.count >= max_watches && !find_wd(wd)) {
        // Asked for first and handed back, because a folder that has a watch
        // already must be recognised even when they have run out.
        inotify_rm_watch(inotify, wd);
        wd = -1;
    }
    return wd;
}

static bool may(int fd, const char *name, int mode)
{
    char path[32];
    if (name)
        return !faccessat(fd, name, mode, 0);
    snprintf(path, sizeof path, "/proc/self/fd/%d", fd);
    return !access(path, mode);
}

// Read it again if we may now see more of it, or less.
static void check_mode(id child, int fd, const char *name)
{
    unsigned state = !may(fd, name, R_OK) ? UNREAD
                   : !may(fd, name, X_OK) ? UNSEARCHABLE : OK;
    if (state != state_of(child)) {
        queue(child, READ);
    } else if (bad_dirs) {
        // It may have been closed for a moment and be open again.  What we
        // tried to read below it meanwhile is worth another try.
        id n = child;
        for (;;) {
            if (state_of(n) == UNREAD || state_of(n) == UNSEARCHABLE)
                queue(n, READ);
            if (N[n].child) {
                n = N[n].child;
                continue;
            }
            while (n != child && !N[n].next)
                n = N[n].parent;
            if (n == child)
                break;
            n = N[n].next;
        }
    }
}

static void new_dir(id parent, const char *name, u64 ino)
{
    id n = node_new(name, fold(ino));
    set_disk(n, disk_of(parent));
    attach(n, parent, name);
    queue(n, READ);
}

// The folder at `place` is one that we know from somewhere else.
static void moved_here(id known, id place, unsigned todo, int fd)
{
    char name[NAME_MAX + 1];
    id parent = N[place].parent;
    if (place == ROOT || is_above(known, place)) {
        // Not possible, so a rename further up is still to be read.
        set_todo(place, todo);
        N[place].flags |= PARKED;
        PUSH(parked, place);
        mismatch(place);
        return;
    }
    strcpy(name, name_of(place));
    if (link_count)
        drain();                        // before links_lost()
    if (N[known].parent)
        detach(known);
    detach(place);
    forget(place);
    attach(known, parent, name);
    stats.moved++;
    if (sweeping)       // the sweep may have passed here already
        queue(known, READ_ALL);
    else                // a chmod may have been reported under another name
        check_mode(known, fd, NULL);
}

struct item { u64 ino, size; u32 name; u8 type; };
enum { A_FILE, A_DIR, UNREAD_FILE, VANISHED };
static VEC(struct item) items;
static VEC(char) listing;
static VEC(u32) inos;

static int by_ino(const void *a, const void *b)
{
    u64 x = ((const struct item *)a)->ino, y = ((const struct item *)b)->ino;
    return (x > y) - (x < y);
}

// The names in the open folder, into `items`.  False if it cannot be listed.
static bool read_names(int fd)
{
    bool sorted = true;
    items.n = listing.n = 0;
    for (;;) {
        ROOM(listing, 32768);
        long size = syscall(SYS_getdents64, fd, listing.p + listing.n,
                            (size_t)(listing.cap - listing.n));
        if (size < 0)
            return false;
        if (!size)
            break;
        for (long at = 0; at < size;) {
            struct dirent64 *entry = (void *)(listing.p + listing.n + at);
            const char *name = entry->d_name;
            at += entry->d_reclen;
            if (name[0] == '.' && (!name[1] || (name[1] == '.' && !name[2])))
                continue;
            if (items.n && items.p[items.n - 1].ino > entry->d_ino)
                sorted = false;
            PUSH(items, (struct item){ entry->d_ino, 0,
                 (u32)(name - listing.p), entry->d_type == DT_DIR });
        }
        listing.n += (u32)size;
    }
    // In inode order, for the sake of spinning disks.  _scan_dir in
    // show-folder-size-index says why.
    if (!sorted)            // then there are two or more
        qsort(items.p, items.n, sizeof *items.p, by_ino);
    return true;
}

static void compare_links(id n)     // whose names are gone from this folder?
{
    u32 gone = 0;
    if (decode(n)) {
        // None had several names when last seen.
        if (noted(n, true)) {
            drain();
            if (noted(n, false))
                links_gone_roughly(disk_of(n));
        }
        return;
    }
    sort_numbers(old_inos.p, old_inos.n);
    // `inos` is in the order of the full numbers, which need not be that of
    // the folded ones.
    static VEC(u32) new_inos;
    new_inos.n = 0;
    ROOM(new_inos, inos.n);
    memcpy(new_inos.p, inos.p, inos.n * sizeof(u32));
    sort_numbers(new_inos.p, inos.n);
    for (u32 i = 0, j = 0; i < old_inos.n; i++) {
        while (j < inos.n && new_inos.p[j] < old_inos.p[i])
            j++;
        if (j < inos.n && new_inos.p[j] == old_inos.p[i])
            j++;
        else
            old_inos.p[gone++] = old_inos.p[i];
    }
    if (!gone)
        return;
    drain();                        // was something written before they went?
    if (noted(n, false))
        for (u32 i = 0; i < gone; i++)
            link_gone(disk_of(n), old_inos.p[i]);
    else
        loose += gone;
}

// Give it a table, if it deserves one.
static bool make_table(id n, bool busy)
{
    struct table t = { .dir = n, .used = rounds };
    if (inos.n < TABLE_LEAST || (!busy && inos.n < TABLE_ALWAYS))
        return false;
    t.cap = inos.n + inos.n / 4 + 16;
    if (inos.n < TABLE_ALWAYS) {
        if (table_bytes > 4 * TABLES_BYTES)
            return false;               // so many at once are no use
        table_bytes += t.cap * sizeof(struct file);
    }
    t.file = table_new(t.cap);
    for (u32 i = 0; i < items.n; i++) {
        struct item *item = &items.p[i];
        const char *name = listing.p + item->name;
        if (item->type != A_FILE)
            continue;
        u64 hash = hash_bytes(name, strlen(name), 0);
        struct file *f = table_place(&t, hash);
        if (size_of(f) != NO_FILE || item->size >= NO_FILE) {
            free(t.file);       // two names look the same, or 256 TB: then
            return false;       // do without
        }
        *f = (struct file){ .name_low = (u32)hash,
                            .name_high = (u16)(hash >> 32),
                            .ino = fold(item->ino) };
        set_file_size(f, item->size);
        t.count++;
    }
    map_set(&table_of, n, tables.n);
    PUSH(tables, t);
    N[n].flags |= TABLE;
    return true;
}

// List `n` and look at each file.  The folders in it follow later.
static void list(id n, int fd, unsigned todo, bool busy)
{
    bool bad, first = state_of(n) == NEW, closed, several = false;
    u64 own = 0;
    struct stat info;
    u32 *noted = map_get(&pending.of, n), disk = disk_of(n);
    if (noted)                          // new files noted there may be in the
        pending.dirs.p[*noted].all = true;      // listing: do not add them
    N[n].flags |= UNSURE;
    listed_now = n;
    bad = !read_names(fd);
    if (bad)
        items.n = 0;
    inos.n = 0;
    ROOM(inos, items.n);
    for (u32 i = 0; i < items.n; i++) {
        struct item *item = &items.p[i];
        const char *name = listing.p + item->name;
        if (item->type == A_DIR && !(disks.p[disk].numbers_differ || n == ROOT))
            continue;
        if (!((i + 1) & 1023))
            drain();                    // 100,000 files take a while
        if (fstatat(fd, name, &info, AT_SYMLINK_NOFOLLOW | AT_NO_AUTOMOUNT)) {
            if (errno == ENOENT) {
                item->type = VANISHED;
            } else if (item->type != A_DIR) {
                item->type = UNREAD_FILE;
                bad = true;
                inos.p[inos.n++] = fold(item->ino);
            }
            continue;
        }
        if (S_ISDIR(info.st_mode)) {
            // In the top folder, see whether listings give the number that a
            // folder really has.  Some file systems do not: overlayfs, and
            // btrfs for a subvolume.
            if (info.st_dev == disks.p[disk].dev) {
                if (item->type == A_DIR && item->ino != info.st_ino)
                    disks.p[disk].numbers_differ = true;
                item->ino = info.st_ino;
                item->size = 0;
            } else {
                item->size = 1;         // it is on another disk
            }
            item->type = A_DIR;
            continue;
        }
        if (item->type == A_DIR) {
            item->type = VANISHED;      // replaced: there will be an event
            continue;
        }
        stats.looked++;
        item->ino = info.st_ino;
        item->size = (u64)info.st_size;
        own += item->size;
        inos.p[inos.n++] = fold(info.st_ino);
        several |= info.st_nlink > 1;
        link_note(disk, &info);
    }
    if (link_count && !first)
        compare_links(n);
    files += (u64)inos.n - file_count(n);
    table_drop(n);
    if (!bad && make_table(n, busy)) {
        set_list(n, no_files, 1);
    } else {
        encode(n, inos.p, inos.n, inos.n, several);
        set_list(n, coded.p, coded.n);
    }
    settle(n, bad ? UNSEARCHABLE : OK, own, bad, N[n].wd < 0);
    // "r--" on a folder: its names can be listed and nothing else.
    closed = !first && N[n].child && !may(fd, NULL, X_OK);

    for (u32 i = 0; i < items.n; i++) {
        if (items.p[i].type != A_DIR)
            continue;
        const char *name = listing.p + items.p[i].name;
        id child = first ? 0 : find_child(n, name);
        // The number of a mount point or subvolume is that of something else.
        if (child && state_of(child) != LEFT_OUT
                && (disk_of(child) != disk ? !items.p[i].size
                    : items.p[i].size || N[child].ino != fold(items.p[i].ino))) {
            detach(child);
            child = 0;
        }
        if (!child) {
            new_dir(n, name, items.p[i].ino);
            child = N[n].child;
        } else if (todo == READ_ALL) {
            queue(child, READ_ALL);
        } else if (closed || state_of(child) == UNREAD
                   || state_of(child) == UNSEARCHABLE) {
            queue(child, READ);
        }
        N[child].flags |= SEEN;
    }
    for (id child = N[n].child, next; child; child = next) {
        next = N[child].next;
        if (N[child].flags & SEEN)
            N[child].flags &= ~SEEN;
        else if (!first)
            detach(child);
    }
    EMPTY(listing);
    EMPTY(items);
    EMPTY(inos);
    listed_now = 0;
    PUSH(unsure, n);
}

static void read_dir(id n)
{
    unsigned todo = todo_of(n);
    int fd, wd;
    id known;
    worked = true;
    set_todo(n, NOTHING);
    fd = open_node(n);
    if (fd < 0) {
        if (n == ROOT && !root_ino) {
            N[n].flags &= ~STALE;
            root_retry = now() + ROOT_RETRY_S;
        } else if (fd == WAIT) {
            set_todo(n, todo);
            if (!(N[n].flags & PARKED)) {
                N[n].flags |= PARKED;
                PUSH(parked, n);
            }
        }
        return;
    }
    if (N[n].wd < 0 && state_of(n) != NEW && by_wd.count >= max_watches) {
        wd = -1;                // only read again; there is still none for it
    } else {
        wd = watch(fd);
        known = wd < 0 ? 0 : find_wd(wd);
        if (known && known != n) {
            moved_here(known, n, todo, fd);
            close(fd);
            return;
        }
        if (wd != N[n].wd) {
            // Also when a folder was deleted and made again with the same
            // inode number, which ext4 likes to do.
            if (N[n].wd >= 0)
                set_remove(&by_wd, n);
            N[n].wd = wd;
            if (wd >= 0)
                set_add(&by_wd, n);
        }
    }
    list(n, fd, todo, false);
    close(fd);
    stats.read++;
}

// One name that is, or was, a folder.  False if a file has taken its place, or
// if it cannot be told.
static bool look_at_dir(id n, int fd, const char *name, u32 bits)
{
    struct stat info;
    id child = find_child(n, name);
    if (!(bits & GONE)) {
        if (!fstatat(fd, name, &info, AT_SYMLINK_NOFOLLOW | AT_NO_AUTOMOUNT)) {
            if (!S_ISDIR(info.st_mode)) {
                if (child)
                    detach(child);
                return false;
            }
            if (!child || bits & ARRIVAL || !same_dir(child, &info)) {
                if (child)
                    detach(child);
                new_dir(n, name, info.st_ino);
            } else if (bits & IN_ATTRIB) {
                check_mode(child, fd, name);
            }
            return true;
        }
        if (errno != ENOENT)
            return false;       // closed just now: listing it notes that
    }
    if (child)
        detach(child);
    return !(bits & CHECK);             // could as well have been a file
}

// Files that were not there when the folder was read.  False if one of them is
// too odd for this, and then nothing was changed.
static bool add_new_files(id n, int fd, const struct batch *b,
                          const struct entry *e)
{
    struct stat info;
    u64 more = 0;
    u32 before = file_count(n), count = before;
    if (!decode(n) && before)
        return false;                   // exact: see link_gone()
    inos.n = 0;
    ROOM(inos, old_inos.n);
    for (u32 i = 0; i < old_inos.n; i++)
        inos.p[inos.n++] = old_inos.p[i] << ROUGH;
    for (u32 i = e->names; i; i = b->names.p[i].next) {
        const struct name *name = &b->names.p[i];
        if (!(name->bits & BORN) || name->bits & GONE)
            continue;
        stats.looked++;
        if (fstatat(fd, b->text.p + name->text, &info,
                    AT_SYMLINK_NOFOLLOW | AT_NO_AUTOMOUNT)) {
            if (errno == ENOENT)
                continue;
            return false;
        }
        if (S_ISDIR(info.st_mode) || info.st_nlink > 1
                || (link_count && link_find(disk_of(n), info.st_ino)))
            return false;
        more += (u64)info.st_size;
        PUSH(inos, fold(info.st_ino));
        count++;
    }
    files += count - before;
    sort_numbers(inos.p, inos.n);
    encode(n, inos.p, inos.n, count, false);
    set_list(n, coded.p, coded.n);
    add_up(n, more);
    return true;
}

// Look at what is noted for a folder.  False if that has to wait.
static bool look(id n, const struct batch *b, const struct entry *e)
{
    bool all = e->all, open = e->all, born = false;
    int fd = -1;
    struct table *t = table_find(n);
    for (u32 i = e->names; i; i = b->names.p[i].next)
        if (!(b->names.p[i].bits & GONE))
            open = true;
    if (open) {
        fd = open_node(n);
        if (fd < 0)
            return fd != WAIT;
        t = table_find(n);
    }
    // First the folders in it.
    for (u32 i = e->names; i; i = b->names.p[i].next) {
        const struct name *name = &b->names.p[i];
        if (name->bits & IN_ISDIR) {
            stats.looked++;
            if (!look_at_dir(n, fd, b->text.p + name->text, name->bits))
                all = true;
        }
        if (!t && name->bits & A_FILE_TOO) {
            if (name->bits & BORN)
                born = true;
            else
                all = true;             // the table was dropped meanwhile
        }
    }
    if (born && !all && !add_new_files(n, fd, b, e))
        all = true;
    // Then the files, one by one if there is a table.
    if (!all && t) {
        u64 more = 0;
        u32 before = t->count;
        t->used = rounds;
        for (u32 i = e->names; i && !all; i = b->names.p[i].next) {
            const struct name *name = &b->names.p[i];
            const char *text = b->text.p + name->text;
            struct stat info;
            bool there = false;
            // A folder and a file may have swapped names: then it is both.
            if (!(name->bits & A_FILE_TOO))
                continue;
            stats.looked++;
            if (!(name->bits & GONE)) {
                there = !fstatat(fd, text, &info,
                                 AT_SYMLINK_NOFOLLOW | AT_NO_AUTOMOUNT);
                if ((!there && errno != ENOENT) || (there
                        && (S_ISDIR(info.st_mode)
                            || (u64)info.st_size >= NO_FILE))) {
                    all = true;         // too odd for a table
                    break;
                }
            }
            u64 hash = hash_bytes(text, strlen(text), 0);
            struct file *f = table_place(t, hash);
            bool known = size_of(f) != NO_FILE;
            if (known) {
                more -= size_of(f);
                if (name->bits & GONE && !(name->bits & WRITTEN))
                    loose++;
                else if (!there || f->ino != fold(info.st_ino))
                    link_gone(disk_of(n), f->ino);
            }
            if (there) {
                if (!known)
                    t->count++;
                *f = (struct file){ .name_low = (u32)hash,
                                    .name_high = (u16)(hash >> 32),
                                    .ino = fold(info.st_ino) };
                set_file_size(f, (u64)info.st_size);
                more += (u64)info.st_size;
                link_note(disk_of(n), &info);
                if (t->count + t->count / 16 + 2 > t->cap)
                    table_grow(t);
            } else if (known) {
                table_take_out(t, f);
            }
        }
        files += (u64)t->count - before;
        add_up(n, more);
        if (!all && t->cap > 64 && t->count < t->cap / 2)
            table_grow(t);              // or rather shrink
    }
    if (all) {
        if (fd < 0) {
            fd = open_node(n);
            if (fd < 0)
                return fd != WAIT;
        }
        list(n, fd, READ, true);
    }
    if (fd >= 0)
        close(fd);
    return true;
}

// No event explained why the path to `n` is wrong.  Walk down from the top to
// the first folder that is not where we have it.
static void look_above(id n)
{
    VEC(id) chain = { 0 };
    char path[PATH_MAX + 1];
    struct stat info;
    for (; n; n = N[n].parent)
        PUSH(chain, n);
    if (chain.p[chain.n - 1] == ROOT)
        while (chain.n) {
            n = chain.p[--chain.n];
            path_of(n, path);
            if (!lstat(path, &info) && same_dir(n, &info))
                continue;
            if (n == ROOT) {
                root_lost = true;
            } else {
                batch_name(&pending, N[n].parent, name_of(n),
                           IN_ISDIR | CHECK);
            }
            break;
        }
    free(chain.p);
}

// --- disks ------------------------------------------------------------------------------

static bool is_path_above(const char *upper, const char *lower)
{
    size_t length = strlen(upper);
    if (length == 1)
        return true;
    return !strncmp(upper, lower, length)
        && (!lower[length] || lower[length] == '/');
}

static int mountinfo = -1;

static char *read_mountinfo(void)       // to be freed
{
    VEC(char) text = { 0 };
    ssize_t size;
    lseek(mountinfo, 0, SEEK_SET);
    do {
        ROOM(text, 4096);
        size = read(mountinfo, text.p + text.n, 4095);
        text.n += size > 0 ? (u32)size : 0;
    } while (size > 0);
    ROOM(text, 1);
    text.p[text.n] = 0;
    return text.p;
}

static void unescape(char *word)        // \040 for a space, and so on
{
    char *to = word;
    for (const char *from = word; *from; from++)
        if (*from == '\\' && from[1] && from[2] && from[3]) {
            *to++ = (char)((from[1] & 3) << 6 | (from[2] & 7) << 3
                           | (from[3] & 7));
            from += 3;
        } else {
            *to++ = *from;
        }
    *to = 0;
}

static void read_mounts(void)
{
    char *text = read_mountinfo();
    for (u32 i = 0; i < mount_points.n; i++)
        free(mount_points.p[i]);
    mount_points.n = 0;
    for (char *line = text, *next; line && *line; line = next) {
        next = strchr(line, '\n');
        if (next)
            *next++ = 0;
        for (int i = 0; i < 4 && line; i++)
            line = (line = strchr(line, ' ')) ? line + 1 : NULL;
        if (!line)
            continue;
        line[strcspn(line, " ")] = 0;
        unescape(line);
        if (is_path_above(root_path, line) && strcmp(root_path, line)) {
            char *copy = strdup(line);
            if (copy)
                PUSH(mount_points, copy);
        }
    }
    free(text);
}

static id find_path(const char *path);

static void mount_check(const char *path)
{
    char above[PATH_MAX];
    const char *slash = strrchr(path, '/');
    id parent;
    if (!slash || (size_t)(slash - path) >= sizeof above)
        return;
    memcpy(above, path, (size_t)(slash - path));
    above[slash - path] = 0;
    parent = find_path(*above ? above : "/");
    if (parent && state_of(parent) != LEFT_OUT)
        batch_name(&pending, parent, slash + 1, IN_ISDIR | CHECK);
}

// A disk was mounted or unmounted, which inotify does not report.
static void mounts_changed(void)
{
    char **old = mount_points.p;
    u32 count = mount_points.n;
    char **copy = calloc(count + 1, sizeof *copy);
    for (u32 i = 0; copy && i < count; i++)
        copy[i] = strdup(old[i]);
    read_mounts();
    for (u32 i = 0; copy && i < count; i++) {
        if (copy[i] && !is_mount_point(copy[i]))
            mount_check(copy[i]);
        for (u32 j = 0; copy[i] && j < mount_points.n; j++)
            if (!strcmp(copy[i], mount_points.p[j]))
                mount_points.p[j][0] ^= 1;          // mark: known before
        free(copy[i]);
    }
    free(copy);
    for (u32 j = 0; j < mount_points.n; j++) {
        if (mount_points.p[j][0] == '/')
            mount_check(mount_points.p[j]);
        else
            mount_points.p[j][0] = '/';
    }
    look_above(ROOT);
}

// --- keeping it small ----------------------------------------------------------------------

// Number the folders anew, without the gaps that deleted ones have left.  Only
// while no list of work refers to any of them.
static void renumber(void)
{
    u32 *new_id = pages(NULL, 0, (size_t)node_end * sizeof(u32));
    struct node *old = N;
    u32 old_end = node_end, old_cap = node_cap;
    id at = ROOT;
    node_end = 1;
    for (id n = ROOT;;) {               // from the top down, children together
        new_id[n] = node_end++;
        if (old[n].child) {
            n = old[n].child;
            continue;
        }
        while (n != ROOT && !old[n].next)
            n = old[n].parent;
        if (n == ROOT)
            break;
        n = old[n].next;
    }
    node_cap = node_end + 256;
    N = pages(NULL, 0, (size_t)node_cap * sizeof *N);
    for (id n = 1; n < old_end; n++)
        if ((at = new_id[n])) {
            N[at] = old[n];
            N[at].parent = new_id[old[n].parent];
            N[at].child = new_id[old[n].child];
            N[at].next = new_id[old[n].next];
            N[at].prev = new_id[old[n].prev];
        }
    node_free = 0;
    for (u32 i = 0; i < tables.n; i++)
        tables.p[i].dir = new_id[tables.p[i].dir];
    for (u32 i = 0; i < unsure.n; i++)
        unsure.p[i] = new_id[unsure.p[i]];
    map_empty(&table_of);
    for (u32 i = 0; i < tables.n; i++)
        map_set(&table_of, tables.p[i].dir, i);
    if (marked.n <= MARKED_MOST) {
        u32 kept = 0;
        for (u32 i = 0; i < marked.n; i++)
            if (new_id[marked.p[i]] && is_marked(new_id[marked.p[i]]))
                marked.p[kept++] = new_id[marked.p[i]];
        marked.n = kept;
    }
    places_changed++;
    pages(old, (size_t)old_cap * sizeof *old, 0);
    pages(new_id, (size_t)old_end * sizeof(u32), 0);
    text_compact();
    for (int i = 0; i < 2; i++) {
        struct set *s = i ? &by_name : &by_wd;
        pages(s->slot, (size_t)s->cap * sizeof(id), 0);
        *s = (struct set){ .by_name = i };
    }
    set_size(&by_wd, dirs + dirs / 4 + 64);
    set_size(&by_name, dirs + dirs / 4 + 64);
    for (id n = 1; n < node_end; n++) {
        if (N[n].wd >= 0)
            set_add(&by_wd, n);
        if (N[n].parent)
            set_add(&by_name, n);
    }
}

static size_t batch_bytes(const struct batch *b)
{
    return BYTES(b->dirs) + BYTES(b->names) + BYTES(b->text) + BYTES(b->find)
         + b->of.cap * 2 * sizeof(u32);
}

static void batch_free(struct batch *b)
{
    FREE(b->dirs);
    FREE(b->names);
    FREE(b->text);
    FREE(b->find);
    free(b->of.key);
    free(b->of.value);
    b->of = (struct map){ 0 };
}

// Returns when to come back, as seconds from `time`, or -1.
static double tidy(double time)
{
    if (worked) {
        worked = false;
        if (!tidy_at)
            tidy_at = time + TIDY_S;
    }
    if (text_waste > text_end / 5 + 32768)
        text_compact();
    if (!dirs || limbo.n || parked.n || stale.n || pending.dirs.n
            || work.dirs.n || to_read_at < to_read.n)
        return -1;                      // not now: ids are in use
    if (!untidy && (!tidy_at || time < tidy_at))
        return tidy_at ? tidy_at - time : -1;

    // What is there to gain?
    tidy_at = 0;
    table_bytes_now();
    size_t some = table_bytes + batch_bytes(&pending) + batch_bytes(&work)
        + BYTES(to_read) + BYTES(old_inos) + BYTES(coded)
        + (buffer_used ? sizeof buffer : 0);
    size_t gaps = text_waste + (node_end - 1 - dirs) * sizeof *N;
    size_t set = dirs + dirs / 4 + 64;
    if (by_name.cap > set)
        gaps += (by_name.cap - set) * 2 * sizeof(id);
    if (loose > link_count + 1000 || link_cap > link_count * 4 + 4096)
        links_clean();
    if (untidy || some + gaps > TIDY_BYTES) {
        tables_make_room(0);
        batch_free(&pending);
        batch_free(&work);
        FREE(to_read);
        FREE(old_inos);
        FREE(coded);
        FREE(limbo);
        FREE(parked);
        FREE(stale);
        if (!unsure.n)
            FREE(unsure);
        to_read_at = 0;
        if (buffer_used)
            madvise(buffer, sizeof buffer, MADV_DONTNEED);
        buffer_used = false;
        // Half of it may be needed again soon.
        if (untidy || gaps > TIDY_BYTES / 2)
            renumber();
        malloc_trim(0);
        untidy = false;
    }
    return -1;
}

// --- the main loop ---------------------------------------------------------------------------

static void start_over(void)
{
    // Closing the old one gives all watches back at once.
    if (inotify >= 0)
        close(inotify);
    inotify = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (inotify < 0)
        die("inotify_init1: %s", strerror(errno));
    batch_empty(&pending);
    batch_empty(&work);
    work_at = to_read_at = 0;
    to_read.n = parked.n = stale.n = limbo.n = unsure.n = 0;
    links_empty();
    while (tables.n)
        free(tables.p[--tables.n].file);
    map_empty(&table_of);
    for (int i = 0; i < 2; i++) {
        struct set *s = i ? &by_name : &by_wd;
        if (s->slot)
            pages(s->slot, (size_t)s->cap * sizeof(id), 0);
        *s = (struct set){ .by_name = i };
    }
    node_end = 1;
    node_free = 0;
    text_end = 1;
    text_waste = 0;
    dirs = bad_dirs = blind_dirs = left_dirs = 0;
    marked.n = 0;
    marks_changed++;
    places_changed++;
    files = 0;
    rechecking = 0;
    events_lost = false;
    root_ino = 0;
    root_retry = 0;
    root_lost = false;
    disks.n = 0;
    PUSH(disks, (struct disk){ 0 });
    sweeping = now();
    if (node_new("", 0) != ROOT)
        die("the first folder has to be number 1");
    queue(ROOT, READ_ALL);
}

static void check_root(void)
{
    // It may have been deleted without a word: while some program still has it
    // open, inotify does not report that.
    struct stat info;
    if (root_ino && (stat(root_path, &info) || !same_dir(ROOT, &info)))
        root_lost = true;
}

static bool interrupted(double stop)
{
    double time = now();
    if (time - last_drain > drain_every / 4)
        drain();
    return time > stop;
}

static void sooner(double *rest, double when)
{
    if (*rest < 0 || when < *rest)
        *rest = when > 0 ? when : 0;
}

// Everything that is waiting for its time.  Returns as step() does.
static double housekeeping(double time)
{
    double rest = -1;
    bool waiting = false;
    u32 kept;
    if (wanted.n) {
        if (time >= next_links) {
            find_links();
            next_links = time + (now() - time) * LINKS_COST_FACTOR;
        } else {
            sooner(&rest, next_links - time);
        }
    }
    if (pending.dirs.n)
        sooner(&rest, due - time);

    kept = 0;
    for (u32 i = 0; i < stale.n; i++) {
        struct since s = stale.p[i];
        if (!(N[s.n].flags & STALE))
            continue;
        if (time - s.when > STALE_S) {
            N[s.n].flags &= ~STALE;
            look_above(s.n);
        } else {
            stale.p[kept++] = s;
        }
    }
    stale.n = kept;
    if (root_lost || events_lost)
        return 0;
    kept = 0;
    for (u32 i = 0; i < parked.n; i++) {
        id n = parked.p[i];
        if (!(N[n].flags & PARKED))
            continue;
        if (path_top(n) == ROOT) {
            N[n].flags &= ~PARKED;
            PUSH(to_read, n);
            waiting = true;
        } else {
            parked.p[kept++] = n;
        }
    }
    parked.n = kept;
    if (waiting || stale.n)
        sooner(&rest, RETRY_S);

    kept = 0;
    for (u32 i = 0; i < limbo.n; i++) {
        struct since s = limbo.p[i];
        if (!(N[s.n].flags & LIMBO))
            continue;
        // Without a watch it could not be recognised again anyway.
        if (time - s.when > LIMBO_S || N[s.n].wd < 0) {
            forget(s.n);
        } else {
            sooner(&rest, s.when + LIMBO_S - time);
            limbo.p[kept++] = s;
        }
    }
    limbo.n = kept;

    if (root_retry) {
        if (time >= root_retry) {
            root_retry = 0;
            sweeping = time;
            queue(ROOT, READ_ALL);
            return 0;
        }
        sweeping = 0;                   // there is nothing to catch up with
        sooner(&rest, root_retry - time);
    } else if (sweeping && !waiting) {
        double took = time - sweeping;
        if (stats.sweep_count == 17)
            memmove(stats.sweeps + 1, stats.sweeps + 2, 15 * sizeof(double));
        else
            stats.sweep_count++;
        stats.sweeps[stats.sweep_count - 1] = took;
        sweeping = 0;
        // Left before the sweep and not read by it.  Should one of them still
        // turn up, it is read as a new folder.
        for (u32 i = 0; i < limbo.n; i++)
            if (N[limbo.p[i].n].flags & LIMBO)
                forget(limbo.p[i].n);
        limbo.n = 0;
        for (u32 i = 0; i < link_cap; i++)
            if (links[i].ino && links[i].unseen) {
                PUSH(wanted, key_of(links[i].disk, fold(links[i].ino)));
                links[i].unseen = 0;
            }
        untidy = true;
        totals_changed = true;
        if (marked.n > MARKED_MOST) {
            marked.n = 0;
            for (id n = 1; n < node_end && marked.n <= MARKED_MOST; n++)
                if (is_marked(n))
                    PUSH(marked, n);
        }
        if (wanted.n)
            return 0;
    }

    if (rechecking) {
        totals_changed = true;
        double took = time - rechecking;
        rechecking = 0;
        rechecked_at = time;
        next_recheck = time + (took * RECHECK_COST_FACTOR > recheck_s
                               ? took * RECHECK_COST_FACTOR : recheck_s);
        stats.rechecks++;
    }
    if (blind_dirs && recheck_s > 0) {
        if (!rechecked_at) {
            rechecked_at = time;        // the first scan counts as one
            next_recheck = time + recheck_s;
        }
        if (time >= next_recheck) {
            rechecking = time;
            for (id n = 1; n < node_end; n++)
                if (N[n].flags & BLIND)
                    queue(n, READ);
            return 0;
        }
        sooner(&rest, next_recheck - time);
    }
    double later = tidy(time);
    if (later >= 0)
        sooner(&rest, later);
    return rest;
}

// Do what is due, for about `slice` seconds.  Returns how long nothing has to
// be done then, or -1 if there is nothing in sight.
static double step(double slice)
{
    double stop = now() + slice;
    drain();
    if (root_lost)
        start_over();
    if (events_lost)
        overflowed();
    if (!work.dirs.n && pending.dirs.n && now() >= due) {
        struct batch empty = work;
        work = pending;
        pending = empty;
        work_at = 0;
        rounds++;
        worked = true;
        round_began = now();
    }
    while (work.dirs.n) {
        if (work_at < work.dirs.n) {
            struct entry e = work.dirs.p[work_at++];
            if (e.dir && !look(e.dir, &work, &e) && N[e.dir].flags & LIVE) {
                bool gone = path_top(e.dir) != ROOT;
                struct entry *again = batch_entry(&pending, e.dir);
                again->all |= e.all;
                again->sought |= e.sought;
                if (gone && e.written)
                    links_lost(e.dir);      // it may never come back
                else
                    again->written |= e.written;
                for (u32 i = e.names; i; i = work.names.p[i].next)
                    batch_name_(&pending, e.dir,
                                work.text.p + work.names.p[i].text,
                                work.names.p[i].bits, true);
            }
        }
        if (work_at >= work.dirs.n) {
            double took = now() - round_began;
            double rest = took * INTERVAL_COST_FACTOR;
            batch_empty(&work);
            work_at = 0;
            tables_make_room(TABLES_BYTES);
            due = now() + (rest < INTERVAL_S ? INTERVAL_S
                           : rest > INTERVAL_MOST_S ? INTERVAL_MOST_S : rest);
        }
        if (interrupted(stop) || events_lost || root_lost)
            return 0;
    }
    while (to_read_at < to_read.n) {
        id n = to_read.p[to_read_at++];
        if (N[n].flags & LIVE && todo_of(n) != NOTHING
                && !(N[n].flags & PARKED))
            read_dir(n);
        if (to_read_at > 4096 && to_read_at > to_read.n / 2) {
            to_read.n -= to_read_at;
            memmove(to_read.p, to_read.p + to_read_at,
                    to_read.n * sizeof(id));
            to_read_at = 0;
        }
        if (interrupted(stop) || events_lost || root_lost)
            return 0;
    }
    to_read.n = to_read_at = 0;
    return housekeeping(now());
}

// --- answers -----------------------------------------------------------------------------------

struct buffer { char *p; size_t n, cap; };

static void put(struct buffer *b, const char *text, size_t size)
{
    if (b->n + size > b->cap) {
        b->cap = (b->n + size) * 3 / 2 + 256;
        b->p = resize(b->p, b->cap);
    }
    memcpy(b->p + b->n, text, size);
    b->n += size;
}

#define put_text(b, text) put(b, text, sizeof(text) - 1)

static void putf(struct buffer *b, const char *format, ...)
{
    char text[256];
    va_list list;
    va_start(list, format);
    int size = vsnprintf(text, sizeof text, format, list);
    va_end(list);
    put(b, text, (size_t)size);
}

// The length of the UTF-8 character here, or 0 if it is not one.
static unsigned utf8(const u8 *at)
{
    if (at[0] >= 0xc2 && at[0] < 0xe0)
        return (at[1] & 0xc0) == 0x80 ? 2 : 0;
    if (at[0] >= 0xe0 && at[0] < 0xf0) {
        if ((at[1] & 0xc0) != 0x80 || (at[2] & 0xc0) != 0x80
                || (at[0] == 0xe0 && at[1] < 0xa0)
                || (at[0] == 0xed && at[1] > 0x9f))
            return 0;
        return 3;
    }
    if (at[0] >= 0xf0 && at[0] < 0xf5) {
        if ((at[1] & 0xc0) != 0x80 || (at[2] & 0xc0) != 0x80
                || (at[3] & 0xc0) != 0x80 || (at[0] == 0xf0 && at[1] < 0x90)
                || (at[0] == 0xf4 && at[1] > 0x8f))
            return 0;
        return 4;
    }
    return 0;
}

static void put_string(struct buffer *b, const char *text)
{
    const u8 *at = (const u8 *)text;
    put_text(b, "\"");
    while (*at) {
        const u8 *from = at;
        while (*at >= 32 && *at < 127 && *at != '"' && *at != '\\')
            at++;
        put(b, (const char *)from, (size_t)(at - from));
        if (!*at)
            break;
        if (*at == '"' || *at == '\\') {
            char pair[2] = { '\\', (char)*at++ };
            put(b, pair, 2);
        } else if (*at < 128) {
            putf(b, "\\u%04x", *at++);
        } else {
            unsigned size = utf8(at);
            if (size)
                put(b, (const char *)at, size);
            else
                putf(b, "\\udc%02x", *at);
            at += size ? size : 1;
        }
    }
    put_text(b, "\"");
}

static bool catching_up(id n)
{
    if (sweeping || wanted.n || root_lost || events_lost)
        return true;
#define COUNTS(other) (!(rechecking && N[other].flags & BLIND)              \
                       && is_above(n, other))   // else a routine look
    // Writing in one folder may change a file that has another name elsewhere.
#define COUNTS_TOO(e) ((e).dir && (COUNTS((e).dir)                          \
        || (link_count && (e).written && may_hold_links((e).dir))))
    for (u32 i = 0; i < pending.dirs.n; i++)
        if (COUNTS_TOO(pending.dirs.p[i]))
            return true;
    for (u32 i = work_at; i < work.dirs.n; i++)
        if (COUNTS_TOO(work.dirs.p[i]))
            return true;
    for (u32 i = to_read_at; i < to_read.n; i++)
        if (todo_of(to_read.p[i]) && COUNTS(to_read.p[i]))
            return true;
    for (u32 i = 0; i < parked.n; i++)
        if (N[parked.p[i]].flags & PARKED && COUNTS(parked.p[i]))
            return true;
    return false;
}

static id next_below(id n, id top)      // in the order: folder, those in it
{
    if (N[n].child)
        return N[n].child;
    while (n != top && !N[n].next)
        n = N[n].parent;
    return n == top ? 0 : N[n].next;
}

static bool any_below(id top, u32 flag, u32 how_many)
{
    if (how_many && flag == BAD && marked.n <= MARKED_MOST) {
        for (u32 i = 0; i < marked.n; i++)
            if ((N[marked.p[i]].flags & (LIVE | BAD)) == (LIVE | BAD)
                    && is_above(top, marked.p[i]))
                return true;
        return false;
    }
    if (how_many)
        for (id n = top; n; n = next_below(n, top))
            if (N[n].flags & flag)
                return true;
    return false;
}

static bool blind_above(id n)
{
    while ((n = N[n].parent))
        if (N[n].flags & BLIND)
            return true;
    return false;
}

static void put_left_out(struct buffer *b, id top)
{
    char path[PATH_MAX + 1];
    bool more = false, listed = marked.n <= MARKED_MOST;
    put_text(b, "[");
    if (left_dirs)
        for (id at = listed ? 0 : top; listed ? at < marked.n : at;
                at = listed ? at + 1 : next_below(at, top)) {
            id n = listed ? marked.p[at] : at;
            if (!(N[n].flags & LIVE) || state_of(n) != LEFT_OUT
                    || !is_above(top, n) || !path_of(n, path))
                continue;
            if (more)
                put_text(b, ", ");
            put_string(b, path);
            more = true;
        }
    put_text(b, "]");
}

static id find_path(const char *path)
{
    char name[NAME_MAX + 1];
    size_t length = strlen(root_path);
    id n = ROOT;
    if (!is_path_above(root_path, path) || !(N[ROOT].flags & LIVE))
        return 0;
    path += length == 1 ? 0 : length;
    while (n) {
        while (*path == '/')
            path++;
        if (!*path)
            return n;
        size_t size = strcspn(path, "/");
        if (size > NAME_MAX)
            return 0;
        memcpy(name, path, size);
        name[size] = 0;
        path += size;
        n = find_child(n, name);
    }
    return 0;
}

static void answer_total(struct buffer *b, id n, const char *path)
{
    bool bad = any_below(n, BAD, bad_dirs);
    const char *status = catching_up(n) ? "catching up"
        : any_below(n, BLIND, blind_dirs) || (blind_dirs && blind_above(n))
        ? "not followed" : bad ? "partial" : "exact";
    put_text(b, "{\"path\": ");
    put_string(b, path);
    putf(b, ", \"bytes\": %llu, \"status\": \"%s\", \"partial\": %s, "
         "\"scanning\": %s, \"other disks\": ",
         (unsigned long long)N[n].total, status, bad ? "true" : "false",
         sweeping ? "true" : "false");
    put_left_out(b, n);
    put_text(b, "}\n");
}

static void answer_totals(struct buffer *b, id top)
{
    char path[PATH_MAX + 1];
    bool above = blind_above(top) || N[top].flags & BLIND;
    // Mark every folder that has one of those below it.
    for (id n = 1; n < node_end; n++)
        for (int i = 0; i < 2; i++) {
            u32 flag = i ? BLIND : BAD, mark = i ? BLIND_BELOW : BAD_BELOW;
            if (N[n].flags & flag)
                for (id m = n; m && !(N[m].flags & mark); m = N[m].parent)
                    N[m].flags |= mark;
        }
    put_text(b, "{\"totals\": {");
    for (id n = top; n; n = next_below(n, top)) {
        if (n != top)
            put_text(b, ", ");
        path_of(n, path);
        put_string(b, path);
        putf(b, ": [%llu, %d, %d, %u]", (unsigned long long)N[n].total,
             !!(N[n].flags & BAD_BELOW), N[n].flags & BLIND_BELOW || above
             || (blind_dirs && blind_above(n)), state_of(n));
    }
    for (id n = 1; n < node_end; n++)
        N[n].flags &= ~(BAD_BELOW | BLIND_BELOW);
    putf(b, "}, \"catching up\": %s}\n", catching_up(ROOT) ? "true" : "false");
}

static void answer_status(struct buffer *b)
{
    put_text(b, "{\"directory\": ");
    put_string(b, root_path);
    putf(b, ", \"catching up\": %s, \"present\": %s, \"directories\": %u, "
         "\"files\": %llu", catching_up(ROOT) ? "true" : "false",
         root_ino && state_of(ROOT) != UNREAD ? "true" : "false", dirs,
         (unsigned long long)files);
    putf(b, ", \"watches\": %u, \"most watches\": %u, \"not followed\": %u, "
         "\"events\": %llu, \"overflows\": %llu, \"re-checks\": %llu",
         by_wd.count, max_watches, blind_dirs, (unsigned long long)stats.events,
         (unsigned long long)stats.overflows,
         (unsigned long long)stats.rechecks);
    putf(b, ", \"names looked at\": %llu, \"directories read\": %llu, "
         "\"directories moved\": %llu, \"stale paths\": %llu, "
         "\"searches for links\": %llu", (unsigned long long)stats.looked,
         (unsigned long long)stats.read, (unsigned long long)stats.moved,
         (unsigned long long)stats.stale, (unsigned long long)stats.searches);
    putf(b, ", \"files with several names\": %u, \"tables\": %u, "
         "\"other disks\": ", link_count, tables.n);
    put_left_out(b, ROOT);
    put_text(b, ", \"sweeps\": [");
    for (u32 i = 0; i < stats.sweep_count; i++)
        putf(b, "%s%.4f", i ? ", " : "", stats.sweeps[i]);
    put_text(b, "]}\n");
}

static void put_error(struct buffer *b, const char *text)
{
    putf(b, "{\"error\": \"%s\"}\n", text);
}

// Somebody shows folders and wants to know when their totals change.
//
// They get a line at once and another whenever it would read differently, at
// most every TELL_S.  "live" says that it is right but for what happened in the
// last moment, and that there will be another line about that.

struct row { char *path; id n; u32 places; u64 bytes, said; };

struct client {
    int fd;
    struct buffer in, out;
    size_t sent;
    VEC(struct row) rows;
    bool behind;                // it did not take the last lines yet
    bool waiting;               // for an answer from others: see drives.c
};
static struct client clients[MAX_CLIENTS];
static u32 client_count;
static u32 told_places, told_marks;
static bool told_sweeping;
static double next_tell;

static void put_row(struct buffer *b, struct row *row)
{
    size_t start = b->n;
    id n = row->n;
    bool followed = n && !root_lost && !sweeping && state_of(n) != NEW;
    put_text(b, "{\"watching\": true, \"path\": ");
    put_string(b, row->path);
    row->bytes = followed ? N[n].total : 0;
    if (!followed) {
        putf(b, ", \"status\": \"%s\"}\n", sweeping || root_lost
             ? "scanning" : "unknown");
    } else {
        bool blind = blind_dirs && (any_below(n, BLIND, blind_dirs)
                                    || blind_above(n));
        putf(b, ", \"bytes\": %llu, \"status\": \"%s\", \"partial\": %s, "
             "\"other disks\": ", (unsigned long long)row->bytes,
             blind ? "not followed" : "live",
             any_below(n, BAD, bad_dirs) ? "true" : "false");
        put_left_out(b, n);
        put_text(b, "}\n");
    }
    u64 said = hash_bytes(b->p + start, b->n - start, 0);
    if (said == row->said)
        b->n = start;
    row->said = said;
}

static bool client_send(struct client *c);

// Returns when to come back, as seconds from now, or -1.
static double tell(void)
{
    bool places = told_places != places_changed, waiting = false;
    bool all = told_marks != marks_changed || told_sweeping != !!sweeping;
    double time;
    if (!totals_changed && !places && !all)
        return -1;
    if (sweeping && told_sweeping)      // nothing to say until that is over
        return -1;
    for (u32 i = 0; i < client_count; i++)
        waiting |= clients[i].rows.n > 0;
    time = now();
    if (waiting && time < next_tell)
        return next_tell - time;
    totals_changed = false;
    told_places = places_changed;
    told_marks = marks_changed;
    told_sweeping = !!sweeping;
    if (!waiting)
        return -1;
    for (u32 i = 0; i < client_count; i++) {
        struct client *c = &clients[i];
        if (c->out.n) {
            c->behind = true;
            continue;
        }
        for (u32 j = 0; j < c->rows.n; j++) {
            struct row *row = &c->rows.p[j];
            id n = row->n;
            if (row->places != places_changed) {
                n = root_lost ? 0 : find_path(row->path);
                row->places = places_changed;
            }
            if (!all && !c->behind && n == row->n
                    && (!n || N[n].total == row->bytes))
                continue;
            row->n = n;
            put_row(&c->out, row);
        }
        c->behind = false;
        client_send(c);                 // if it is gone, poll() will say so
    }
    // Rows are cheap, but there may be thousands of them.
    next_tell = now() + (now() - time) * INTERVAL_COST_FACTOR;
    if (next_tell < time + TELL_S)
        next_tell = time + TELL_S;
    return -1;
}

static void row_drop(struct client *c, u32 i)
{
    free(c->rows.p[i].path);
    c->rows.p[i] = c->rows.p[--c->rows.n];
}

static void row_add(struct client *c, struct buffer *b, const char *path, id n)
{
    u32 i = 0;
    while (i < c->rows.n && strcmp(c->rows.p[i].path, path))
        i++;
    if (i == c->rows.n) {
        char *copy = c->rows.n < MAX_ROWS ? strdup(path) : NULL;
        if (!copy) {
            put_error(b, "too many folders to watch");
            return;
        }
        PUSH(c->rows, (struct row){ .path = copy });
    }
    struct row *row = &c->rows.p[i];
    row->n = n;
    row->places = places_changed;
    row->said = 0;
    put_row(b, row);
}

// --- requests: as much of JSON as they need --------------------------------------------------------

static const char *skip_space(const char *at)
{
    while (*at == ' ' || *at == '\t' || *at == '\r' || *at == '\n')
        at++;
    return at;
}

static int hex4(const char *at)
{
    int value = 0;
    for (int i = 0; i < 4; i++) {
        char c = at[i];
        int digit = c >= '0' && c <= '9' ? c - '0'
                  : c >= 'a' && c <= 'f' ? c - 'a' + 10
                  : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
        if (digit < 0)
            return -1;
        value = value << 4 | digit;
    }
    return value;
}

// The string that starts here, into `to`, which has to be as long as what is
// left of the text: nothing gets longer.  Returns what follows, NULL if bad.
static const char *get_string(const char *at, char *to)
{
    static const char plain[] = "\"\\/bfnrt", meant[] = "\"\\/\b\f\n\r\t";
    if (*at++ != '"')
        return NULL;
    while (*at != '"') {
        if ((u8)*at < 32)
            return NULL;                // the end as well
        if (*at != '\\') {
            *to++ = *at++;
            continue;
        }
        at++;
        if (*at != 'u') {
            const char *found = *at ? strchr(plain, *at) : NULL;
            if (!found)
                return NULL;
            *to++ = meant[found - plain];
            at++;
            continue;
        }
        int code = hex4(at + 1);
        if (code <= 0)
            return NULL;
        at += 5;
        if (code >= 0xdc80 && code <= 0xdcff) {
            *to++ = (char)(code - 0xdc00);      // a byte that is not UTF-8
            continue;
        }
        if (code >= 0xd800 && code < 0xe000) {
            int low = code < 0xdc00 && at[0] == '\\' && at[1] == 'u'
                    ? hex4(at + 2) : -1;
            if (low < 0xdc00 || low > 0xdfff)
                return NULL;
            code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
            at += 6;
            *to++ = (char)(0xf0 | code >> 18);
            *to++ = (char)(0x80 | (code >> 12 & 63));
            *to++ = (char)(0x80 | (code >> 6 & 63));
            *to++ = (char)(0x80 | (code & 63));
        } else if (code < 0x80) {
            *to++ = (char)code;
        } else if (code < 0x800) {
            *to++ = (char)(0xc0 | code >> 6);
            *to++ = (char)(0x80 | (code & 63));
        } else {
            *to++ = (char)(0xe0 | code >> 12);
            *to++ = (char)(0x80 | (code >> 6 & 63));
            *to++ = (char)(0x80 | (code & 63));
        }
    }
    *to = 0;
    return at + 1;
}

// Skip a value that nobody asked about, without looking closely.
static const char *skip_value(const char *at, char *scratch)
{
    unsigned depth = 0;
    const char *start = at;
    for (; *at; at++) {
        if (*at == '"') {
            at = get_string(at, scratch);
            if (!at)
                return NULL;
            at--;
        } else if (*at == '[' || *at == '{') {
            depth++;
        } else if (*at == ']' || *at == '}') {
            if (!depth)
                return at == start ? NULL : at;
            depth--;
        } else if (*at == ',' && !depth) {
            return at == start ? NULL : at;
        }
    }
    return NULL;
}

// The path without ".", ".." and doubled slashes.  It gets no longer.
static void clean_path(char *path, const char *at)
{
    char *to = path;
    while (*at) {
        while (*at == '/')
            at++;
        size_t size = strcspn(at, "/");
        if (!size)
            break;
        if (size == 2 && at[0] == '.' && at[1] == '.') {
            while (to > path && *--to != '/')
                ;
        } else if (size != 1 || at[0] != '.') {
            *to++ = '/';
            memcpy(to, at, size);
            to += size;
        }
        at += size;
    }
    if (to == path)
        *to++ = '/';
    *to = 0;
}

// Somebody asks: do now what would otherwise wait for the end of the rest.
static void hurry(void)
{
    static double not_before;
    double began = now(), stop = began + ASKED_S;
    if (sweeping || began < not_before || (!pending.dirs.n && !work.dirs.n
                                           && !wanted.n && to_read_at == to_read.n))
        return;
    // Looking may lead to a search for other names, and that to another look.
    for (int i = 0; i < 4 && !sweeping && now() < stop; i++) {
        due = 0;
        if (step(stop - now()) != 0 && !pending.dirs.n)
            break;
    }
    not_before = now() + (now() - began) * ASKED_COST_FACTOR;
}

struct request { bool good; char *ask, *path, *space; };        // free .space

static struct request read_request(const char *line)
{
    size_t size = strlen(line) + 1;
    char *space = resize(NULL, size * 5);
    char *key = space, *ask = space + size, *path = space + 2 * size;
    char *scratch = space + 3 * size, *clean = space + 4 * size;
    struct request r = { .space = space };
    const char *at = skip_space(line);
    if (*at == '{')
        at = skip_space(at + 1);
    else
        at = NULL;
    while (at && *at != '}') {
        at = get_string(at, key);
        if (!at || *(at = skip_space(at)) != ':')
            return r;
        at = skip_space(at + 1);
        bool is_ask = !strcmp(key, "ask"), is_path = !strcmp(key, "path");
        if (*at == '"' && (is_ask || is_path)) {
            at = get_string(at, is_ask ? ask : path);
            *(is_ask ? &r.ask : &r.path) = is_ask ? ask : path;
        } else {
            at = skip_value(at, scratch);
        }
        if (!at)
            break;
        at = skip_space(at);
        if (*at == ',') {
            at = skip_space(at + 1);
            if (*at != '"')
                at = NULL;
        } else if (*at != '}') {
            at = NULL;
        }
    }
    r.good = at && !*skip_space(at + 1);
    if (r.good && r.path && r.path[0] == '/') {    // else it has no end
        clean_path(clean, r.path);
        r.path = clean;
    }
    return r;
}

static void answer(struct client *c, struct buffer *b, const char *line)
{
    struct request r = read_request(line);
    const char *ask = r.ask ? r.ask : "";
    // Otherwise a change of a moment ago, still unread, would be missing from
    // a total that is called exact.
    drain();
    check_root();
    hurry();
    if (!r.good) {
        put_error(b, "not a JSON object");
    } else if (!strcmp(ask, "status")) {
        answer_status(b);
    } else if (strcmp(ask, "total") && strcmp(ask, "totals")
               && strcmp(ask, "watch") && strcmp(ask, "forget")) {
        put_error(b, "ask for total, totals, watch, forget or status");
    } else if (!r.path || r.path[0] != '/') {
        put_error(b, "path has to be absolute");
    } else {
        id n = root_lost ? 0 : find_path(r.path);
        if (!strcmp(ask, "watch")) {
            row_add(c, b, r.path, n);
        } else if (!strcmp(ask, "forget")) {
            for (u32 i = c->rows.n; i--;)       // no answer: nothing to say
                if (!strcmp(c->rows.p[i].path, r.path))
                    row_drop(c, i);
        } else if (!n || state_of(n) == NEW) {
            put_text(b, "{\"path\": ");
            put_string(b, r.path);
            put_text(b, ", \"error\": \"not a folder that is known here\"}\n");
        } else if (!strcmp(ask, "total")) {
            answer_total(b, n, r.path);
        } else {
            answer_totals(b, n);
        }
    }
    free(r.space);
}

// --- the socket ------------------------------------------------------------------------------------

static int listener = -1;
static int lifeline = -1;               // whom this belongs to: see drives.c
#define SOCKET_NAME "show-folder-size.sock"
static void (*answer_to)(struct client *, struct buffer *, const char *) = answer;
static void (*client_gone)(int fd);
static char socket_path[108];

static void client_close(u32 i)
{
    if (clients[i].fd == lifeline)
        _exit(0);
    if (client_gone)
        client_gone(clients[i].fd);
    close(clients[i].fd);
    while (clients[i].rows.n)
        row_drop(&clients[i], 0);
    free(clients[i].rows.p);
    free(clients[i].in.p);
    free(clients[i].out.p);
    clients[i] = clients[--client_count];
}

static bool client_send(struct client *c)       // false if it is gone
{
    while (c->sent < c->out.n) {
        ssize_t size = send(c->fd, c->out.p + c->sent, c->out.n - c->sent,
                            MSG_NOSIGNAL | MSG_DONTWAIT);
        if (size < 0)
            return errno == EAGAIN || errno == EINTR;
        c->sent += (size_t)size;
    }
    free(c->out.p);
    c->out = (struct buffer){ 0 };
    c->sent = 0;
    if (c->behind)
        totals_changed = true;          // so that tell() looks at it again
    return true;
}

static bool client_answer(struct client *c)     // the lines that are complete
{
    // One at a time: who does not fetch the answers gets no more of them.
    char *end;
    while (!c->out.n && !c->waiting && c->in.n
           && (end = memchr(c->in.p, '\n', c->in.n))) {
        size_t size = (size_t)(end - c->in.p) + 1;
        *end = 0;
        if (strlen(c->in.p) + 1 != size)
            put_error(&c->out, "not a JSON object");
        else
            answer_to(c, &c->out, c->in.p);
        memmove(c->in.p, c->in.p + size, c->in.n - size);
        c->in.n -= size;
        if (!client_send(c))
            return false;
    }
    if (!c->in.n) {
        free(c->in.p);
        c->in = (struct buffer){ 0 };
    }
    return true;
}

static bool client_talk(struct client *c, short what)
{
    static char data[4096];
    if (what & POLLOUT && !client_send(c))
        return false;
    if (what & POLLIN) {
        ssize_t size = recv(c->fd, data, sizeof data, MSG_DONTWAIT);
        if (!size || (size < 0 && errno != EAGAIN && errno != EINTR))
            return false;
        if (size > 0)
            put(&c->in, data, (size_t)size);
    } else if (what & (POLLHUP | POLLERR | POLLNVAL)) {
        return false;
    }
    if (!client_answer(c))
        return false;
    return c->out.n || c->in.n <= MAX_REQUEST;
}

static void client_accept(void)
{
    struct ucred who;
    socklen_t size = sizeof who;
    int fd = accept4(listener, NULL, NULL, SOCK_CLOEXEC | SOCK_NONBLOCK);
    if (fd < 0)
        return;
    // The file mode already sees to this.  A second lock costs nothing.
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &who, &size)
            || (who.uid && who.uid != getuid())
            || client_count >= MAX_CLIENTS)
        close(fd);
    else
        clients[client_count++] = (struct client){ .fd = fd };
}

// Sleep until something happens, for `rest` seconds at most, or without limit
// if it is negative.  `events` is whether an inotify event counts.
static void wait_and_serve(double rest, bool events)
{
    struct pollfd fds[3 + MAX_CLIENTS];
    u32 count = client_count;
    struct timespec limit = { (time_t)(rest > 0 ? rest : 0), 0 };
    limit.tv_nsec = (long)((rest > 0 ? rest - (double)limit.tv_sec : 0) * 1e9);
    fds[0] = (struct pollfd){ .fd = listener, .events = POLLIN };
    fds[1] = (struct pollfd){ .fd = mountinfo, .events = POLLPRI };
    fds[2] = (struct pollfd){ .fd = events ? inotify : -1, .events = POLLIN };
    for (u32 i = 0; i < count; i++)
        fds[3 + i] = (struct pollfd){ .fd = clients[i].fd,
            .events = clients[i].out.n ? POLLOUT : POLLIN };
    if (elsewhere) {                    // do not keep a disk from unmounting
        elsewhere = chdir("/") != 0;
    }
    if (ppoll(fds, 3 + count, rest < 0 ? NULL : &limit, NULL) <= 0)
        return;
    if (fds[1].revents)
        mounts_changed();
    for (u32 i = count; i--;)
        if (fds[3 + i].revents && !client_talk(&clients[i], fds[3 + i].revents))
            client_close(i);
    if (fds[0].revents)
        client_accept();
}

static int connect_to(const char *path)
{
    struct sockaddr_un address = { .sun_family = AF_UNIX };
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    memcpy(address.sun_path, path, strlen(path) + 1);
    if (fd >= 0 && connect(fd, (void *)&address, sizeof address)) {
        close(fd);
        return -1;
    }
    return fd;
}

static void on_term(int number)
{
    (void)number;
    unlink(socket_path);
    _exit(0);
}

static void open_socket(void)
{
    struct sockaddr_un address = { .sun_family = AF_UNIX };
    struct stat info;
    int other = connect_to(socket_path);
    mode_t before;
    if (other >= 0)
        die("already running: %s", socket_path);
    if (!lstat(socket_path, &info) && S_ISSOCK(info.st_mode))
        unlink(socket_path);            // left behind by a crash
    listener = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    memcpy(address.sun_path, socket_path, sizeof socket_path);
    before = umask(0177);               // never open to others, not even
    if (listener < 0                    // between bind and chmod
            || bind(listener, (void *)&address, sizeof address)
            || listen(listener, 8))
        die("%s: %s", socket_path, strerror(errno));
    umask(before);
    struct sigaction end = { .sa_handler = on_term };
    sigaction(SIGTERM, &end, NULL);
    sigaction(SIGINT, &end, NULL);
    sigaction(SIGHUP, &end, NULL);
}

static int ask_running(const char *path)
{
    struct buffer question = { 0 };
    char full[PATH_MAX], text[4096];
    ssize_t size;
    int fd = connect_to(socket_path);
    if (fd < 0)
        die("no tracker behind %s (%s)", socket_path, strerror(errno));
    if (path) {
        if (!realpath(path, full))
            die("%s: %s", path, strerror(errno));
        put_text(&question, "{\"ask\": \"total\", \"path\": ");
        put_string(&question, full);
        put_text(&question, "}\n");
    } else {
        put_text(&question, "{\"ask\": \"status\"}\n");
    }
    if (send(fd, question.p, question.n, MSG_NOSIGNAL) != (ssize_t)question.n)
        die("no answer");
    free(question.p);
    while ((size = read(fd, text, sizeof text)) > 0) {
        fwrite(text, 1, (size_t)size, stdout);
        if (text[size - 1] == '\n')
            return 0;
    }
    die("no answer");
    return 1;
}

static u32 default_watches(void)
{
    char text[32] = "";
    int fd = open("/proc/sys/fs/inotify/max_user_watches", O_RDONLY | O_CLOEXEC);
    ssize_t size = fd < 0 ? 0 : read(fd, text, sizeof text - 1);
    if (fd >= 0)
        close(fd);
    const char *at = text;
    u64 value = size > 0 ? number(&at) / WATCH_SHARE : 0;
    long count = sysconf(_SC_PHYS_PAGES), page = sysconf(_SC_PAGESIZE);
    if (count > 0 && page > 0) {
        u64 most = (u64)count * (u64)page / MEMORY_SHARE / WATCH_BYTES;
        if (value > most)
            value = most;
    }
    return !value ? 8192 : value > UINT32_MAX / 2 ? UINT32_MAX / 2 : (u32)value;
}

// Follow root_path, for ever.  `fd` is a connection that is there already, or -1.
static void follow(int fd)
{
    if (getrandom(seed, sizeof seed, 0) != sizeof seed)
        seed[0] = (u64)getpid() * 0x9e3779b97f4a7c15ull;
    // Huge pages would fill 2 MB where 4 kB are used.
    prctl(PR_SET_THP_DISABLE, 1, 0, 0, 0);
    mallopt(M_MMAP_THRESHOLD, 65536);
    mallopt(M_TRIM_THRESHOLD, 65536);
    if (fd >= 0) {
        lifeline = fd;
        clients[client_count++] = (struct client){ .fd = fd };
    }
    elsewhere = true;
    mountinfo = open("/proc/self/mountinfo", O_RDONLY | O_CLOEXEC);
    if (mountinfo >= 0)
        read_mounts();
    start_over();
    for (;;) {
        double rest = step(SLICE_S), later = tell(), pause = due - now();
        if (later >= 0)
            sooner(&rest, later);
        if (pause > 0 && rest != 0) {
            // Resting between two rounds.  Events are left to gather, but not
            // for so long that the kernel runs out of room for them.
            double nap = drain_every;
            if (pause < nap)
                nap = pause;
            wait_and_serve(rest < 0 || nap < rest ? nap : rest, false);
        } else {
            wait_and_serve(rest, true);
        }
    }
}

// Let everything else go first, on the processor and on the disk.
static void step_back(void)
{
    errno = 0;
    if (nice(10) == -1 && errno)
        errno = 0;                      // then not
    // ioprio_set(this process, only when the disk is idle).  Has an effect with
    // the schedulers that hard drives usually get, and none with others.
    syscall(SYS_ioprio_set, 1, 0, 3 << 13);
}

#include "drives.c"

#define USAGE "usage: %s [DIRECTORY] [--without PATH]\n"                    \
    "       %s --drives|--only [DIRECTORY...]\n    "              \
    "[--socket PATH]\n    [--max-watches N] [--recheck SECONDS] "            \
    "[--background]\n    | --ask PATH | --status"

int main(int count, char **words)
{
    const char *directory = NULL, *where = NULL, *ask = NULL;
    bool status = false, all = false;
    recheck_s = RECHECK_S;
    max_watches = default_watches();
    for (int i = 1; i < count; i++) {
        const char *word = words[i], *next = words[i + 1];
        if (!strcmp(word, "--status"))
            status = true;
        else if (!strcmp(word, "--drives"))
            all = every_drive = true;
        else if (!strcmp(word, "--only"))
            all = true;
        else if (!strcmp(word, "--background"))
            step_back();
        else if (word[0] != '-') {
            drives_add(word);
            directory = named.p[0];
        }
        else if (!next)
            die(USAGE, words[0], words[0]);
        else if (!strcmp(word, "--socket") && ++i)
            where = next;
        else if (!strcmp(word, "--ask") && ++i)
            ask = next;
        else if (!strcmp(word, "--without") && ++i)
            PUSH(without, words[i]);
        else if (!strcmp(word, "--max-watches") && ++i)
            max_watches = option_number(next);
        else if (!strcmp(word, "--recheck") && ++i)
            recheck_s = strtod(next, NULL);
        else
            die("what is %s?", word);
    }
    if (where) {
        if (snprintf(socket_path, sizeof socket_path, "%s", where)
                >= (int)sizeof socket_path)
            die("the path of the socket is too long");
    } else {
        const char *runtime = getenv("XDG_RUNTIME_DIR");
        if (!runtime)
            die("XDG_RUNTIME_DIR is not set; use --socket");
        if (snprintf(socket_path, sizeof socket_path, "%s/" SOCKET_NAME, runtime)
                >= (int)sizeof socket_path)
            die("the path of the socket is too long");
    }
    if (status || ask)
        return ask_running(ask);
    if (!all && named.n > 1)
        die(USAGE, words[0], words[0]);
    if (!directory)
        directory = all ? "/" : getenv("HOME");
    if (!directory || !realpath(directory, root_path))
        die("not a folder: %s", directory ? directory : "(HOME is not set)");
    struct stat info;
    if (stat(root_path, &info) || !S_ISDIR(info.st_mode))
        die("not a folder: %s", root_path);
    if (socket_path[0] != '/') {        // we are about to go to /
        char here[PATH_MAX];
        if (!getcwd(here, sizeof here)
                || strlen(here) + strlen(socket_path) + 2 > sizeof socket_path)
            die("the path of the socket is too long");
        memmove(socket_path + strlen(here) + 1, socket_path,
                strlen(socket_path) + 1);
        memcpy(socket_path, here, strlen(here));
        socket_path[strlen(here)] = '/';
    }
    open_socket();
    if (all)
        drives_main();
    follow(-1);
}
