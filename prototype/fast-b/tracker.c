// Linux, C11. Build: gcc -std=c11 -O2 -Wall -Wextra tracker.c -o tracker
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <mntent.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

typedef unsigned long long U;
typedef __int128 Size;
static volatile sig_atomic_t stop;
static void finish(int sig) {
    (void)sig;
    stop = 1;
}
static void fail(const char *what) {
    perror(what);
    exit(1);
}
static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec * 1e-9;
}
static void *resize(void *p, size_t bytes) {
    if (!bytes) {
        free(p);
        return NULL;
    }
    p = realloc(p, bytes);
    if (!p)
        fail("realloc");
    return p;
}

static int notify = -1, limit, mounts = -1;
static double interval = 30, due, sweeps[128];
static unsigned nsweep;
static U events, overflows, rechecks, looked, reads, files;
static int directories, watches;
static char root[PATH_MAX];
static bool present;
static dev_t disk;

// st_dev alone misses bind mounts, which could even point to an ancestor.
// Refresh the list on mount namespace notifications.
static char **points;
static size_t npoints;
static void read_mounts(void) {
    while (npoints)
        free(points[--npoints]);
    FILE *f = setmntent("/proc/self/mounts", "r");
    if (!f)
        fail("mounts");
    struct mntent entry;
    char buf[65536];
    size_t n = strlen(root);
    while (getmntent_r(f, &entry, buf, sizeof buf)) {
        const char *p = entry.mnt_dir;
        if (strncmp(p, root, n) || !p[n] || (n != 1 && p[n] != '/'))
            continue;
        if (npoints >= 1048576) {
            errno = E2BIG;
            fail("mount count");
        }
        points = resize(points, (npoints + 1) * sizeof *points);
        if (!(points[npoints++] = strdup(p)))
            fail("mount path");
    }
    endmntent(f);
}
static bool mounted(const char *path) {
    for (size_t i = 0; i < npoints; i++)
        if (!strcmp(path, points[i]))
            return true;
    return false;
}

// A directory is both a tree node and an intrusive queue item. Dead
// items in the queue survive only until their turn. No recursion on paths.
// Reserve address space, touch pages only as needed. Index zero is null.
// With <2^28 files, even summing INT64_MAX for each fits in 96 bits.
typedef uint32_t Id;
typedef struct Dir {
    uint64_t low;
    ino_t ino;
    uint16_t *tags; // Followed by the NUL-terminated basename.
    uint32_t high;
    Id parent, child, next, queue, chain;
    int wd, bad, blind;
    unsigned count : 24;
    unsigned queued : 1, dead : 1, seen : 1, partial : 1, unwatched : 1, mount : 1, deep : 1,
        links : 1;
} Dir;
static Dir arena[2000001], *top;
static Id allocated, available, head, *tail = &head, *table;
static Dir *node(Id id) { return id ? arena + id : NULL; }
static Id indexof(Dir *d) { return d ? (Id)(d - arena) : 0; }
static char *basename_of(Dir *d) { return (char *)(d->tags + d->count); }
static Size total(Dir *d) { return ((Size)d->high << 64) | d->low; }
static void release(Dir *d) {
    d->next = available;
    available = indexof(d);
}
static unsigned buckets;
static Dir *after(Dir *d, Dir *base) {
    if (d->child)
        return node(d->child);
    while (d != base && !d->next)
        d = node(d->parent);
    return d == base ? NULL : node(d->next);
}
static char *pathof(Dir *d, char *buf) {
    char *p = buf + PATH_MAX - 1;
    *p = 0;
    for (; d; d = node(d->parent)) {
        size_t n = strlen(basename_of(d));
        if (!d->parent && n == 1 && *p == '/')
            break;
        if ((size_t)(p - buf) < n + !!d->parent)
            return NULL;
        p -= n;
        memcpy(p, basename_of(d), n);
        if (d->parent)
            *--p = '/';
    }
    return p;
}
static void enqueue(Dir *d, bool deep) {
    d->deep |= deep;
    if (!d->queued) {
        d->queued = true;
        d->queue = 0;
        *tail = indexof(d);
        tail = &d->queue;
    }
}
static Dir *make(Dir *parent, const char *name, ino_t ino) {
    if (!available && allocated >= 2000000) {
        errno = E2BIG;
        fail("tree");
    }
    Dir *d = node(available ? available : ++allocated);
    available = d->next;
    *d = (Dir){.tags = resize(NULL, strlen(name) + 1)};
    directories++;
    strcpy(basename_of(d), name);
    d->ino = ino;
    d->parent = indexof(parent);
    enqueue(d, false);
    return d;
}
static Id *slot(int wd) {
    Id *p = &table[(unsigned)wd & (buckets - 1)];
    while (*p && node(*p)->wd != wd)
        p = &node(*p)->chain;
    return p;
}
static void detach(Dir *d, bool remove) {
    if (!d->wd)
        return;
    *slot(d->wd) = d->chain;
    if (remove)
        inotify_rm_watch(notify, d->wd);
    watches--;
    d->wd = 0;
}
static void attach(Dir *d, int fd) {
    if (!d->wd && watches >= limit)
        return;
    char proc[64];
    snprintf(proc, sizeof proc, "/proc/self/fd/%d", fd);
    int wd = inotify_add_watch(notify, proc,
                               IN_ONLYDIR | IN_CREATE | IN_DELETE | IN_MODIFY | IN_ATTRIB |
                                   IN_MOVED_FROM | IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF);
    if (wd == d->wd)
        return;
    detach(d, true);
    if (wd < 0)
        return;
    Dir *old = node(*slot(wd));
    if (old) {
        // The old path will be reconciled independently. Never transplant a
        // possibly stale subtree or make a cycle on RENAME_EXCHANGE.
        detach(old, false);
        enqueue(old->parent ? node(old->parent) : old, false);
    }
    if ((unsigned)watches >= buckets * 2) {
        unsigned n = buckets * 2;
        Id *t = calloc(n, sizeof *t);
        if (!t)
            fail("watch table");
        for (unsigned i = 0; i < buckets; i++)
            for (Dir *a = node(table[i]), *next; a; a = next) {
                next = node(a->chain);
                unsigned j = a->wd & (n - 1);
                a->chain = t[j];
                t[j] = indexof(a);
            }
        free(table);
        table = t;
        buckets = n;
    }
    Id *p = slot(wd);
    d->wd = wd;
    d->chain = *p;
    *p = indexof(d);
    watches++;
}
static void add(Dir *d, Size size, int bad, int blind) {
    for (; d; d = node(d->parent)) {
        Size value = total(d) + size;
        d->low = (uint64_t)value;
        d->high = (uint32_t)(value >> 64);
        d->bad += bad;
        d->blind += blind;
    }
}

// Tags are a negative filter only. A collision can schedule an extra
// listing but never transfers a size from one file to another.
static uint64_t changed[512];
static bool anylink, secondary;
static void remember(Dir *d) {
    if (!d->links)
        return;
    for (unsigned i = 0; i < d->count; i++) {
        unsigned t = d->tags[i];
        if (t & 32768) {
            changed[(t & 32767) >> 6] |= UINT64_C(1) << (t & 63);
            anylink = true;
        }
    }
}
static void aliases(void) {
    if (!anylink)
        return;
    for (Dir *d = top; d; d = after(d, top)) {
        for (unsigned i = 0; i < d->count; i++) {
            unsigned t = d->tags[i] & 32767;
            if (changed[t >> 6] & (UINT64_C(1) << (t & 63))) {
                enqueue(d, false);
                break;
            }
        }
    }
    memset(changed, 0, sizeof changed);
    anylink = false;
}
static void drop(Dir *d) {
    add(node(d->parent), -total(d), -d->bad, -d->blind);
    Dir *end = node(d->parent);
    while (d != end) {
        if (d->child) {
            Dir *c = node(d->child);
            d->child = c->next;
            d = c;
            continue;
        }
        Dir *parent = node(d->parent);
        remember(d);
        free(d->tags);
        detach(d, true);
        directories--;
        files -= d->count;
        d->dead = true;
        if (!d->queued)
            release(d);
        d = parent;
    }
}

// Reconcile child names against a temporary sorted vector, avoiding a
// permanent hash table per folder and quadratic work on wide trees.
static int byname(const void *a, const void *b) {
    return strcmp(basename_of(*(Dir *const *)a), basename_of(*(Dir *const *)b));
}
static Dir **children;
static size_t capacity;
static uint16_t *scratch;
static unsigned room;
static void scan(Dir *d) {
    char buf[PATH_MAX], *path = pathof(d, buf);
    bool deep = d->deep, bad = false, blind = false;
    d->deep = false;
    Size own = total(d);
    size_t n = 0;
    for (Dir *c = node(d->child); c; c = node(c->next)) {
        own -= total(c);
        c->seen = false;
        if (n == capacity) {
            capacity = capacity ? 2 * capacity : 16;
            children = resize(children, capacity * sizeof *children);
        }
        children[n++] = c;
    }
    if (n > 1)
        qsort(children, n, sizeof *children, byname);
    bool linked = false;
    Size sum = 0;
    unsigned count = 0;
    int fd = -1;
    struct stat st;
    if (path && d->parent && mounted(path)) {
        d->mount = true;
        detach(d, true);
        goto done;
    }
    fd = path ? open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC) : -1;
    if (fd < 0 || fstat(fd, &st)) {
        bad = true;
        if (!d->parent) {
            struct stat info;
            present = path && !lstat(path, &info) && S_ISDIR(info.st_mode);
            if (!present)
                detach(d, true);
        }
        goto done;
    }
    if (!d->parent) {
        present = true;
        disk = st.st_dev;
    }
    if (st.st_dev != disk) {
        d->mount = true;
        detach(d, true);
        goto done;
    }
    d->mount = false;
    // An ancestor may have been exchanged. List the opened object under
    // its own watch and reconcile the parent before answering.
    if (d->ino != st.st_ino) {
        if (d->parent)
            enqueue(node(d->parent), false);
        d->ino = st.st_ino;
        deep = true;
    }
    attach(d, fd);
    blind = !d->wd;
    bool searchable = !faccessat(fd, ".", X_OK, 0);
    reads++;
    _Alignas(struct dirent64) char entries[16384];
    for (;;) {
        ssize_t len = getdents64(fd, entries, sizeof entries);
        if (len <= 0) {
            if (len < 0)
                bad = true;
            break;
        }
        for (ssize_t i = 0; i < len;) {
            struct dirent64 *e = (void *)(entries + i);
            i += e->d_reclen;
            char *s = e->d_name;
            if (!strcmp(s, ".") || !strcmp(s, ".."))
                continue;
            if (!searchable) {
                bad = true;
                continue;
            }
            ino_t ino = e->d_ino;
            if (e->d_type != DT_DIR) {
                looked++;
                if (fstatat(fd, s, &st, AT_SYMLINK_NOFOLLOW)) {
                    if (errno != ENOENT)
                        bad = true;
                    continue;
                }
                ino = st.st_ino;
                if (!S_ISDIR(st.st_mode)) {
                    if (count == 0xffffff) {
                        bad = true;
                        continue;
                    }
                    if (count == room) {
                        room = room ? 2 * room : 32;
                        scratch = resize(scratch, room * sizeof *scratch);
                    }
                    unsigned tag = (ino ^ (ino >> 32)) & 32767;
                    if (st.st_nlink > 1) {
                        tag |= 32768;
                        linked = true;
                    }
                    scratch[count++] = tag;
                    sum += st.st_size;
                    continue;
                }
            }
            size_t lo = 0, hi = n;
            while (lo < hi) {
                size_t mid = (lo + hi) / 2;
                if (strcmp(basename_of(children[mid]), s) < 0)
                    lo = mid + 1;
                else
                    hi = mid;
            }
            Dir *c = lo < n && !strcmp(basename_of(children[lo]), s) ? children[lo] : NULL;
            if (!c) {
                c = make(d, s, ino);
                c->next = d->child;
                d->child = indexof(c);
            } else if (deep || c->ino != ino || (!c->wd && !c->mount && !c->unwatched))
                enqueue(c, deep || c->ino != ino);
            c->seen = true;
        }
        if (stop)
            break;
    }
done:
    if (fd >= 0)
        close(fd);
    for (Id *p = &d->child; *p;) {
        Dir *c = node(*p);
        if (c->seen)
            p = &c->next;
        else {
            *p = c->next;
            drop(c);
        }
    }
    add(d, sum - own, bad - d->partial, blind - d->unwatched);
    d->partial = bad;
    d->unwatched = blind;
    // A secondary listing can itself race an unlink. Keep the OLD
    // linked tags until we know whether the listing has changed. If the
    // tag list is identical, the next event still finds every old tag.
    bool propagate =
        !secondary || count != d->count ||
        (count && (linked || d->links) && memcmp(d->tags, scratch, count * sizeof *scratch));
    if (propagate)
        remember(d);
    d->links = linked;
    files -= d->count;
    files += count;
    if (files >= (1u << 28)) {
        errno = E2BIG;
        fail("file count");
    }
    if (count != d->count) {
        size_t bytes = strlen(basename_of(d)) + 1 + count * sizeof *scratch;
        if (count > d->count)
            d->tags = resize(d->tags, bytes);
        memmove(d->tags + count, basename_of(d), bytes - count * sizeof *scratch);
        if (count < d->count)
            d->tags = resize(d->tags, bytes);
        d->count = count;
    }
    if (count)
        memcpy(d->tags, scratch, count * sizeof *scratch);
    if (propagate)
        remember(d);
}
static void work(void) {
    while (head && !stop) {
        Dir *d = node(head);
        head = d->queue;
        if (!head)
            tail = &head;
        d->queued = false;
        if (d->dead)
            release(d);
        else
            scan(d);
    }
}
static void reconcile(void) {
    work();
    secondary = true;
    // Keep serving clients even under sustained link churn. Pending
    // tags keep catching-up true and trigger another pass before sleep.
    for (int pass = 0; pass < 2 && anylink && !stop; pass++) {
        aliases();
        work();
    }
    secondary = false;
}
static void reset(void) {
    double start = now();
    if (top) {
        drop(top);
        work();
        close(notify);
        free(table);
    }
    read_mounts();
    buckets = 64;
    table = calloc(buckets, sizeof *table);
    if (!table)
        fail("table");
    notify = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (notify < 0)
        fail("inotify");
    memset(changed, 0, sizeof changed);
    anylink = false;
    top = make(NULL, root, 0);
    reconcile();
    if (nsweep < 128)
        sweeps[nsweep++] = now() - start;
    due = now() + interval;
}
static bool drain(void) {
    _Alignas(struct inotify_event) char data[32768];
    for (int turn = 0; turn < 64; turn++) {
        ssize_t n = read(notify, data, sizeof data);
        if (n < 0) {
            if (errno == EAGAIN)
                return false;
            if (errno == EINTR)
                continue;
            fail("events");
        }
        for (ssize_t i = 0; i < n;) {
            struct inotify_event *e = (void *)(data + i);
            i += sizeof *e + e->len;
            events++;
            if (e->mask & IN_Q_OVERFLOW) {
                overflows++;
                reset();
                return true;
            }
            Dir *d = node(*slot(e->wd));
            if (!d)
                continue;
            if (e->mask & IN_IGNORED)
                detach(d, false);
            if (e->mask & (IN_IGNORED | IN_MOVE_SELF | IN_DELETE_SELF | IN_UNMOUNT)) {
                enqueue(d->parent ? node(d->parent) : d, false);
                enqueue(d, true);
            } else {
                // tar restores directory metadata from the leaves up.
                // A healthy subtree already has its own notifications.
                // Revisit descendants after a failed access, since a
                // chmod on an ancestor may have made them readable.
                enqueue(d, !e->len && d->bad);
                if (e->len && (e->mask & IN_ISDIR) && (e->mask & IN_ATTRIB))
                    for (Dir *c = node(d->child); c; c = node(c->next))
                        if (!strcmp(basename_of(c), e->name)) {
                            enqueue(c, c->bad != 0);
                            break;
                        }
            }
        }
    }
    return true;
}

// Strict bounded JSON reader. Keep paths as bytes, including surrogateescape.
static char *ws(char *p) { return p + strspn(p, " \t\r\n"); }
static int utf(const unsigned char *p) {
    unsigned a = *p;
    if (a < 128)
        return 1;
    if (a < 194 || a > 244)
        return 0;
    int len = a < 224 ? 2 : a < 240 ? 3 : 4;
    for (int i = 1; i < len; i++)
        if ((p[i] & 192) != 128)
            return 0;
    if ((a == 224 && p[1] < 160) || (a == 237 && p[1] >= 160) || (a == 240 && p[1] < 144) ||
        (a == 244 && p[1] >= 144))
        return 0;
    return len;
}
static int hex4(char *s) {
    int x = 0;
    for (int i = 0; i < 4; i++) {
        int c = (unsigned char)s[i];
        if (c >= '0' && c <= '9')
            c -= '0';
        else if ((c | 32) >= 'a' && (c | 32) <= 'f')
            c = (c | 32) - 'a' + 10;
        else
            return -1;
        x = x * 16 + c;
    }
    return x;
}
static char *string(char *p, char *out) {
    if (*p != '"')
        return NULL;
    p++;
    char *start = out;
    while (*p != '"') {
        if ((unsigned char)*p < 32 || out - start >= PATH_MAX - 1)
            return NULL;
        if (*p != '\\') {
            int n = utf((unsigned char *)p);
            if (!n)
                return NULL;
            memcpy(out, p, n);
            p += n;
            out += n;
            continue;
        }
        p++;
        if (!*p)
            return NULL;
        const char *esc = "\"\\/bfnrt", *a = strchr(esc, *p);
        if (a) {
            *out++ = "\"\\/\b\f\n\r\t"[a - esc];
            p++;
            continue;
        }
        if (*p++ != 'u')
            return NULL;
        int c = hex4(p);
        if (c <= 0)
            return NULL;
        p += 4;
        if (c >= 0xd800 && c <= 0xdbff) {
            if (strncmp(p, "\\u", 2))
                return NULL;
            int b = hex4(p + 2);
            if (b < 0xdc00 || b > 0xdfff)
                return NULL;
            p += 6;
            c = 65536 + (c - 0xd800) * 1024 + b - 0xdc00;
        } else if (c >= 0xdc80 && c <= 0xdcff) {
            *out++ = (char)c;
            continue;
        } else if (c >= 0xdc00 && c <= 0xdfff)
            return NULL;
        if (c < 128)
            *out++ = c;
        else {
            if (c >= 65536) {
                *out++ = 240 | (c >> 18);
                *out++ = 128 | ((c >> 12) & 63);
            } else if (c >= 2048)
                *out++ = 224 | (c >> 12);
            if (c >= 2048)
                *out++ = 128 | ((c >> 6) & 63);
            else
                *out++ = 192 | (c >> 6);
            *out++ = 128 | (c & 63);
        }
    }
    if (out - start >= PATH_MAX)
        return NULL;
    *out = 0;
    return p + 1;
}
static char ask[PATH_MAX + 4], patharg[PATH_MAX + 4], skip[PATH_MAX + 4];
static char *value(char *p, int depth) {
    if (depth > 32)
        return NULL;
    p = ws(p);
    if (*p == '"')
        return string(p, skip);
    if (*p == '{' || *p == '[') {
        bool object = *p == '{';
        char end = object ? '}' : ']';
        p = ws(p + 1);
        if (*p == end)
            return p + 1;
        for (;;) {
            char *dst = NULL;
            if (object) {
                p = string(p, skip);
                if (!p)
                    return NULL;
                if (!depth)
                    dst = !strcmp(skip, "ask") ? ask : !strcmp(skip, "path") ? patharg : NULL;
                p = ws(p);
                if (*p != ':')
                    return NULL;
                p = ws(p + 1);
            }
            if (dst)
                *dst = 0;
            p = dst && *p == '"' ? string(p, dst) : value(p, depth + 1);
            if (!p)
                return NULL;
            p = ws(p);
            if (*p == end)
                return p + 1;
            if (*p != ',')
                return NULL;
            p = ws(p + 1);
        }
    }
    if (!strncmp(p, "true", 4) || !strncmp(p, "null", 4))
        return p + 4;
    if (!strncmp(p, "false", 5))
        return p + 5;
    if (*p == '-')
        p++;
    const char *digits = "0123456789";
    if (*p == '0')
        p++;
    else {
        size_t n = strspn(p, digits);
        if (!n)
            return NULL;
        p += n;
    }
    if (*p == '.') {
        p++;
        size_t n = strspn(p, digits);
        if (!n)
            return NULL;
        p += n;
    }
    if (*p == 'e' || *p == 'E') {
        p++;
        if (*p == '+' || *p == '-')
            p++;
        size_t n = strspn(p, digits);
        if (!n)
            return NULL;
        p += n;
    }
    return p;
}

static void quote(FILE *f, const char *s) {
    putc('"', f);
    for (const unsigned char *p = (const unsigned char *)s; *p;) {
        int n = utf(p);
        if (!n) {
            fprintf(f, "\\udc%02x", *p++);
        } else if (*p < 32) {
            fprintf(f, "\\u%04x", *p++);
        } else if (n == 1) {
            if (*p == '"' || *p == '\\')
                putc('\\', f);
            putc(*p++, f);
        } else {
            fwrite(p, 1, n, f);
            p += n;
        }
    }
    putc('"', f);
}
static const char *truth(bool b) { return b ? "true" : "false"; }
static char *decimal(Size x) {
    static char digits[48];
    char *p = digits + 47;
    do {
        *--p = '0' + x % 10;
        x /= 10;
    } while (x);
    return p;
}
static Dir *find(char *path) {
    size_t n = strlen(root);
    if (!present || strncmp(root, path, n) || (n > 1 && path[n] && path[n] != '/'))
        return NULL;
    Dir *d = top;
    for (char *s = path + n; *s;) {
        if (*s == '/') {
            s++;
            continue;
        }
        size_t k = strcspn(s, "/");
        if (k == 1 && *s == '.') {
            s++;
            continue;
        }
        if (k == 2 && !memcmp(s, "..", 2)) {
            if (!d->parent)
                return NULL;
            d = node(d->parent);
        } else {
            d = node(d->child);
            while (d && (strncmp(basename_of(d), s, k) || basename_of(d)[k]))
                d = node(d->next);
            if (!d)
                return NULL;
        }
        s += k;
    }
    return d;
}
static int blind(Dir *d) {
    if (d->blind)
        return d->blind;
    for (d = node(d->parent); d; d = node(d->parent))
        if (d->unwatched)
            return 1;
    return 0;
}
static void answer(FILE *f, char *line, size_t len, bool busy) {
    ask[0] = patharg[0] = 0;
    char *p = memchr(line, 0, len) ? NULL : value(line, 0);
    char buf[PATH_MAX];
    if (!p || *ws(p))
        goto error;
    if (!strcmp(ask, "status")) {
        fprintf(f,
                "{\"catching "
                "up\":%s,\"present\":%s,\"directories\":%d,\"files\":%llu,\"watches\":%d,\"not "
                "followed\":%d,\"overflows\":%llu,\"re-checks\":%llu,\"events\":%llu,\"names "
                "looked at\":%llu,\"directories read\":%llu,\"sweeps\":[",
                truth(busy), truth(present), directories, files, watches, top->blind, overflows,
                rechecks, events, looked, reads);
        for (unsigned i = 0; i < nsweep; i++)
            fprintf(f, "%s%.6f", i ? "," : "", sweeps[i]);
        fputs("]}\n", f);
        return;
    }
    Dir *d = find(patharg);
    if (!d)
        goto error;
    if (!strcmp(ask, "total")) {
        fputs("{\"path\":", f);
        quote(f, patharg);
        fprintf(f, ",\"bytes\":%s,\"status\":\"%s\",\"partial\":%s,\"other disks\":[",
                decimal(total(d)),
                busy       ? "catching up"
                : blind(d) ? "not followed"
                : d->bad   ? "partial"
                           : "exact",
                truth(d->bad));
        bool comma = false;
        for (Dir *a = d; a; a = after(a, d))
            if (a->mount) {
                char *s = pathof(a, buf);
                if (!s)
                    continue;
                if (comma)
                    putc(',', f);
                quote(f, s);
                if (ftell(f) > 64 * 1024 * 1024)
                    break;
                comma = true;
            }
        fputs("]}\n", f);
        return;
    }
    if (!strcmp(ask, "totals")) {
        fprintf(f, "{\"catching up\":%s,\"totals\":{", truth(busy));
        for (Dir *a = d; a; a = after(a, d)) {
            char *s = pathof(a, buf);
            if (!s)
                continue;
            if (a != d)
                putc(',', f);
            quote(f, s);
            fprintf(f, ":[%s,%d,%d,0]", decimal(total(a)), a->bad, blind(a));
            if (ftell(f) > 64 * 1024 * 1024)
                break;
        }
        fputs("}}\n", f);
        return;
    }
error:
    fputs("{\"error\":\"invalid request or unknown folder\"}\n", f);
}

#define CLIENTS 64
#define LINE 65536
#define OUTPUT (64u << 20)
typedef struct {
    char in[LINE + 1];
    size_t used, len, pos;
    char *out;
} Client;
static Client clients[CLIENTS];
static size_t pending;
static bool catchup(void) {
    struct stat st;
    if (!lstat(root, &st) && S_ISDIR(st.st_mode)) {
        if (!present || st.st_ino != top->ino || st.st_dev != disk)
            enqueue(top, true);
    } else if (present)
        enqueue(top, true);
    double until = now() + 0.025;
    for (;;) {
        bool more = drain();
        if (stop || (!head && !more && !anylink))
            return false;
        reconcile();
        if (now() > until)
            return true;
    }
}
static bool serve(Client *c, int fd, short flags) {
    if (flags & (POLLERR | POLLNVAL | POLLHUP))
        return false;
    if (flags & POLLIN) {
        ssize_t n = read(fd, c->in + c->used, LINE - c->used);
        if (n <= 0)
            return n < 0 && errno == EAGAIN;
        c->used += n;
    }
    for (int round = 0; round < 16; round++) {
        if (c->out) {
            ssize_t n = write(fd, c->out + c->pos, c->len - c->pos);
            if (n <= 0)
                return n < 0 && errno == EAGAIN;
            c->pos += n;
            if (c->pos != c->len)
                return true;
            pending -= c->len;
            free(c->out);
            c->out = NULL;
        }
        char *nl = memchr(c->in, '\n', c->used);
        if (!nl)
            return c->used < LINE;
        *nl = 0;
        FILE *f = open_memstream(&c->out, &c->len);
        if (!f)
            return false;
        answer(f, c->in, nl - c->in, catchup());
        if (fclose(f) || c->len > OUTPUT || pending + c->len > 2 * OUTPUT) {
            free(c->out);
            c->out = NULL;
            return false;
        }
        pending += c->len;
        c->pos = 0;
        size_t k = nl - c->in + 1;
        c->used -= k;
        memmove(c->in, c->in + k, c->used);
    }
    return true;
}
static void loop(int listener) {
    struct pollfd p[CLIENTS + 3] = {{listener, POLLIN, 0}};
    for (int i = 3; i < CLIENTS + 3; i++)
        p[i].fd = -1;
    double batch = 0;
    while (!stop) {
        double t = now(), wake = 0;
        if (top->blind || !present || (!top->wd && top->partial)) {
            if (t >= due) {
                if (!top->wd)
                    enqueue(top, true);
                else
                    for (Dir *d = top; d; d = after(d, top))
                        if (d->unwatched)
                            enqueue(d, false);
                reconcile();
                rechecks++;
                double elapsed = 20 * (now() - t);
                due = now() + (interval > elapsed ? interval : elapsed);
            }
            wake = due;
        }
        if (batch && now() >= batch) {
            catchup();
            batch = 0;
            continue;
        }
        if (batch && (!wake || wake > batch))
            wake = batch;
        double ms = (wake - now()) * 1000 + 1;
        int timeout = !wake ? -1 : ms < 0 ? 0 : ms > 1e9 ? 1000000000 : (int)ms;
        if (anylink)
            timeout = 0;
        p[1] = (struct pollfd){batch ? -1 : notify, POLLIN, 0};
        p[2] = (struct pollfd){mounts, POLLPRI, 0};
        // Close the gap between checking stop and entering the idle wait.
        sigset_t mask, old;
        sigemptyset(&mask);
        sigaddset(&mask, SIGTERM);
        sigaddset(&mask, SIGINT);
        sigprocmask(SIG_BLOCK, &mask, &old);
        struct timespec delay = {timeout / 1000, timeout % 1000 * 1000000L};
        int ready = stop ? 0 : ppoll(p, CLIENTS + 3, timeout < 0 ? NULL : &delay, &old);
        int error = errno;
        sigprocmask(SIG_SETMASK, &old, NULL);
        if (stop)
            break;
        if (ready < 0) {
            errno = error;
            if (errno == EINTR)
                continue;
            fail("poll");
        }
        if (p[2].revents) {
            reset();
            continue;
        }
        if (anylink)
            catchup();
        if (p[1].revents)
            batch = now() + 0.05;
        for (int i = 3; i < CLIENTS + 3; i++)
            if (p[i].revents) {
                Client *c = &clients[i - 3];
                if (!serve(c, p[i].fd, p[i].revents)) {
                    close(p[i].fd);
                    p[i].fd = -1;
                    if (c->out) {
                        pending -= c->len;
                        free(c->out);
                    }
                    c->out = NULL;
                    c->used = 0;
                } else
                    p[i].events = c->out ? POLLOUT : POLLIN;
            }
        if (p[0].revents) {
            int fd = accept4(listener, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
            if (fd < 0)
                continue;
            int i = 3;
            while (i < CLIENTS + 3 && p[i].fd >= 0)
                i++;
            if (i < CLIENTS + 3)
                p[i] = (struct pollfd){fd, POLLIN, 0};
            else
                close(fd);
        }
    }
}
int main(int argc, char **argv) {
    char *sock = NULL, *dir = NULL, *question = NULL;
    bool status = false;
    limit = 4096;
    FILE *fp = fopen("/proc/sys/fs/inotify/max_user_watches", "r");
    if (fp) {
        int n;
        if (fscanf(fp, "%d", &n) == 1)
            limit = n / 2;
        fclose(fp);
    }
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--status"))
            status = true;
        else if (!strcmp(argv[i], "--socket") && i + 1 < argc)
            sock = argv[++i];
        else if (!strcmp(argv[i], "--ask") && i + 1 < argc)
            question = argv[++i];
        else if (!strcmp(argv[i], "--max-watches") && i + 1 < argc) {
            long n = strtol(argv[++i], NULL, 10);
            if (n < 0 || n > INT_MAX)
                return 2;
            limit = n;
        } else if (!strcmp(argv[i], "--recheck") && i + 1 < argc) {
            interval = strtod(argv[++i], NULL);
            if (!isfinite(interval) || interval <= 0)
                return 2;
        } else if (!dir)
            dir = argv[i];
        else
            return 2;
    }
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (!sock || strlen(sock) >= sizeof addr.sun_path)
        return 2;
    strcpy(addr.sun_path, sock);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0)
        fail("socket");
    signal(SIGPIPE, SIG_IGN);
    if (status || question) {
        if (connect(fd, (void *)&addr, sizeof addr))
            fail("connect");
        FILE *out = fdopen(fd, "r+");
        if (!out)
            fail("socket stream");
        if (status)
            fputs("{\"ask\":\"status\"}\n", out);
        else {
            fputs("{\"ask\":\"total\",\"path\":", out);
            quote(out, question);
            fputs("}\n", out);
        }
        fflush(out);
        int c;
        while ((c = fgetc(out)) != EOF) {
            putchar(c);
            if (c == '\n')
                return 0;
        }
        return 1;
    }
    if (!dir || !realpath(dir, root))
        fail("root");
    struct sigaction sa = {.sa_handler = finish};
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    umask(0177);
    struct stat owner;
    if (!lstat(sock, &owner)) {
        if (!S_ISSOCK(owner.st_mode) || owner.st_uid != getuid())
            return 1;
        if (!connect(fd, (void *)&addr, sizeof addr) || errno != ECONNREFUSED) {
            fputs("already running\n", stderr);
            return 1;
        }
        if (unlink(sock))
            fail("stale socket");
    }
    if (bind(fd, (void *)&addr, sizeof addr) || listen(fd, 64) || lstat(sock, &owner))
        fail("listen");
    mounts = open("/proc/self/mountinfo", O_RDONLY | O_CLOEXEC);
    reset();
    loop(fd);
    struct stat end;
    if (!lstat(sock, &end) && owner.st_dev == end.st_dev && owner.st_ino == end.st_ino)
        unlink(sock);
    return 0;
}
