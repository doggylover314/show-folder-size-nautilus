// drives.c -- one small process for each drive, and one in front of them.
//
// Part of tracker.c, which includes it.  `tracker --drives FOLDER...` follows
// the folders that are named and every local drive that is mounted, now or later.
//
// WHY A PROCESS FOR EACH
//
// A drive may take ten seconds to wake up, and a broken one may never answer.
// Whoever reads from it hangs for that long.  So nobody else may have to wait
// for whoever that is: not the home folder, and not the one who answers.  Such a
// process takes about a third of a megabyte, most of it shared.  It also makes
// letting go of a drive simple: end the process.
//
// Each follows one tree and stops at everything that is mounted in it.  This one
// adds up the parts: the total of /home is what the process for / says of it,
// plus what the one for /home/me says.  It never touches a drive itself.
//
// WHICH ONES
//
// The folders named, first.  Then what is mounted with one of the LOCAL file
// systems, "/" last, because hardly anybody looks at the sizes in there.  Not:
//
//   * Network folders.  inotify says nothing about what other computers change.
//     And reading a whole file server because somebody looked at one folder is
//     nothing to do unasked.
//   * What shows a part of a drive a second time (a bind mount).
//   * What this user may not read.
//
// What is left out is named in the answer, and whoever asked can measure it.
//
// WHEN
//
// Those that are there at the start are read then, one after the other.  One that
// is mounted later is left alone until somebody asks about a folder on it, or one
// that contains it.  While a drive is being read it cannot be unmounted, and a
// backup that mounts a drive, copies and unmounts it must not fail because of us.
//
// They are read one after the other, so that the home folder is ready first and
// two partitions of one hard drive are not read against each other.

static const char *const LOCAL[] = {
    "ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "jfs", "reiserfs", "nilfs2",
    "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "zfs", "bcachefs", "hfsplus",
    "ufs", "udf",
    // Encrypted folders.  Changes to them only ever come through the mount.
    "fuse.gocryptfs", "fuse.cryfs", NULL
};
// Good enough for a folder that was named.
static const char *const NAMED[] = {
    "tmpfs", "ramfs", "overlay", "ecryptfs", "aufs", NULL
};

#define DRIVES_MOST 24u
#define SCAN_MOST_S 120.0       // then the next one starts all the same
#define RELEASED_S 30.0         // leave a drive alone that is to be unmounted
#define ANSWER_S 2.0            // a process that has not answered by then hangs
#define LEAST_WATCHES 512u      // with fewer it is not worth starting one

struct mount { u32 id; u64 disk; char *root, *path; bool local, good; };

struct drive {
    char *path;                 // where it is mounted, or the folder named
    bool named, keep;
    bool resting;               // do not read it before somebody asks
    u32 id;                     // of the mount
    struct client link;         // .fd is -1 while no process is running
    pid_t pid;
    bool scanned, asked;        // asked: for its status
    double since, not_before;
    u32 failures, granted, watches;
    u64 dirs, files, blind;
};
static VEC(struct drive *) drives;
static VEC(char *) named;
static bool every_drive;                // or only what is in those named

enum { LIVE_NOW, EXACT, CATCHING_UP, NOT_FOLLOWED, SCANNING, UNKNOWN };
static const char *const STATUS[] = {
    "live", "exact", "catching up", "not followed", "scanning", "unknown"
};

struct part {                   // of a view: a folder on one drive
    char *path;
    struct drive *drive;
    u64 bytes;
    u8 status;
    bool partial, heard;
    VEC(char *) left;           // drives in it
};
struct view {                   // a folder that somebody asked about
    int fd;                     // who
    char *path;
    bool once, status, behind;
    double deadline;            // for `once`
    u64 said;
    VEC(struct part) parts;     // [0] is the folder itself
};
static VEC(struct view *) views;

static void drives_add(const char *path) { PUSH(named, strdup(path)); }

static char *copy_of(const char *text)
{
    char *copy = strdup(text);
    if (!copy)
        die("out of memory");
    return copy;
}

// --- the table of mounts ----------------------------------------------------------

static bool is_one_of(const char *word, const char *const *list)
{
    for (; *list; list++)
        if (!strcmp(*list, word))
            return true;
    return false;
}

// The word that starts at `at`, ended with a zero.  Returns what follows.
static char *next_word(char *at, char **word)
{
    *word = at;
    at += strcspn(at, " ");
    if (*at)
        *at++ = 0;
    return at;
}

typedef VEC(struct mount) mount_list;

// Of several at one place only the last can be seen.
static void mounts_read(mount_list *list)
{
    char *text = read_mountinfo();
    list->n = 0;
    for (char *line = text, *next; line && *line; line = next) {
        struct mount m = { 0 };
        char *word, *type;
        next = strchr(line, '\n');
        if (next)
            *next++ = 0;
        line = next_word(line, &word);
        const char *digits = word;
        m.id = (u32)number(&digits);
        line = next_word(line, &word);
        line = next_word(line, &word);
        digits = word;
        u64 major = number(&digits), minor = *digits++ == ':' ? number(&digits) : 0;
        m.disk = major << 32 | minor;
        line = next_word(line, &m.root);
        line = next_word(line, &m.path);
        type = strstr(line, " - ");
        if (!type || major + minor == 0)
            continue;
        next_word(type + 3, &type);
        unescape(m.root);
        unescape(m.path);
        m.local = is_one_of(type, LOCAL);
        m.good = m.local || is_one_of(type, NAMED);
        for (u32 i = 0; i < list->n; i++)
            if (!strcmp(list->p[i].path, m.path)) {
                free(list->p[i].root);
                free(list->p[i].path);
                list->p[i] = list->p[--list->n];
                break;
            }
        m.root = copy_of(m.root);
        m.path = copy_of(m.path);
        PUSH(*list, m);
    }
    free(text);
}

static void mounts_free(mount_list *list)
{
    while (list->n) {
        free(list->p[--list->n].root);
        free(list->p[list->n].path);
    }
    free(list->p);
}

static bool in_named(const char *path)
{
    for (u32 i = 0; i < named.n; i++)
        if (is_path_above(named.p[i], path))
            return true;
    return false;
}

// Of a drive that is mounted twice the first in this order is followed: one that
// is in the home folder, or else the one with the shorter path.
static int by_rank(const void *a, const void *b)
{
    const struct mount *x = a, *y = b;
    size_t n = strlen(x->path), m = strlen(y->path);
    if (in_named(x->path) != in_named(y->path))
        return in_named(x->path) ? -1 : 1;
    return n != m ? (n > m) - (n < m) : (x->id > y->id) - (x->id < y->id);
}

// --- views --------------------------------------------------------------------------

static void ask_drive(struct drive *d, const char *what, const char *path)
{
    if (d->link.fd < 0)
        return;
    putf(&d->link.out, "{\"ask\": \"%s\"", what);
    if (path) {
        put_text(&d->link.out, ", \"path\": ");
        put_string(&d->link.out, path);
    }
    put_text(&d->link.out, "}\n");
    client_send(&d->link);              // if it is gone, poll() will say so
}

static bool is_ready(const struct drive *d)
{
    return d->link.fd >= 0 && d->scanned;
}

static struct drive *drive_at(const char *path)
{
    for (u32 i = 0; i < drives.n; i++)
        if (!strcmp(drives.p[i]->path, path))
            return drives.p[i];
    return NULL;
}

static struct drive *drive_above(const char *path)
{
    struct drive *best = NULL;
    for (u32 i = 0; i < drives.n; i++)
        if (is_path_above(drives.p[i]->path, path)
                && (!best || strlen(drives.p[i]->path) > strlen(best->path)))
            best = drives.p[i];
    return best;
}

static void left_free(struct part *part)
{
    while (part->left.n)
        free(part->left.p[--part->left.n]);
    FREE(part->left);
}

// Stop hearing about a folder that no view needs any longer.
static void part_free(struct view *view, struct part part)
{
    bool needed = view->once || !strcmp(part.drive->path, part.path);
    for (u32 i = 0; i < views.n && !needed; i++)
        for (u32 j = 0; j < views.p[i]->parts.n && !needed; j++)
            needed = !views.p[i]->once
                && !strcmp(views.p[i]->parts.p[j].path, part.path);
    if (!needed)
        ask_drive(part.drive, "forget", part.path);
    left_free(&part);
    free(part.path);
}

static void parts_free(struct view *view)
{
    while (view->parts.n) {
        struct part last = view->parts.p[--view->parts.n];
        part_free(view, last);
    }
}

static void view_drop(u32 i)
{
    struct view *view = views.p[i];
    views.p[i] = views.p[--views.n];
    parts_free(view);
    FREE(view->parts);
    free(view->path);
    free(view);
}

static struct part *part_at(struct view *view, const char *path)
{
    for (u32 i = 0; i < view->parts.n; i++)
        if (!strcmp(view->parts.p[i].path, path))
            return &view->parts.p[i];
    return NULL;
}

static void part_add(struct view *view, struct drive *d, const char *path)
{
    PUSH(view->parts, (struct part){ .path = copy_of(path), .drive = d });
    ask_drive(d, view->once ? "total" : "watch", path);
}

struct sum { u64 bytes; u8 status; bool partial, waiting; VEC(char *) left; };

static void add_part(struct sum *sum, struct view *view, struct part *part)
{
    if (!part->heard)
        sum->waiting = true;
    sum->bytes += part->bytes;
    sum->partial |= part->partial;
    if (part->status > sum->status)
        sum->status = part->status;
    for (u32 i = 0; i < part->left.n; i++) {
        struct part *in_it = part_at(view, part->left.p[i]);
        if (in_it && in_it != part && in_it->status < SCANNING)
            add_part(sum, view, in_it);
        else
            PUSH(sum->left, part->left.p[i]);
    }
}

static struct client *client_of(int fd)
{
    for (u32 i = 0; i < client_count; i++)
        if (clients[i].fd == fd)
            return &clients[i];
    return NULL;
}

// Say what is known, if that is all there is to know.  Returns whether it was
// said, or would have been, had it been anything new.
static bool view_tell(struct view *view, bool late)
{
    struct client *c = client_of(view->fd);
    struct sum sum = { 0 };
    if (!c)
        return true;
    if (view->parts.n)
        add_part(&sum, view, &view->parts.p[0]);
    else
        sum.status = UNKNOWN;
    if (sum.waiting && !late)
        goto out;
    if (sum.waiting)
        sum.status = SCANNING;
    if (c->out.n && !view->once) {
        view->behind = true;
        goto out;
    }
    size_t start = c->out.n;
    put_text(&c->out, "{");
    if (!view->once)
        put_text(&c->out, "\"watching\": true, ");
    put_text(&c->out, "\"path\": ");
    put_string(&c->out, view->path);
    if (sum.status >= SCANNING && !view->once) {
        putf(&c->out, ", \"status\": \"%s\"}\n", STATUS[sum.status]);
    } else if (sum.status == UNKNOWN) {
        put_text(&c->out, ", \"error\": \"not a folder that is known here\"}\n");
    } else {
        // Those who ask once are told "partial" as a status as well.
        putf(&c->out, ", \"bytes\": %llu, \"status\": \"%s\", \"partial\": %s, "
             "\"scanning\": %s, \"other disks\": [",
             (unsigned long long)sum.bytes,
             sum.status == EXACT && sum.partial ? "partial" : STATUS[sum.status],
             sum.partial ? "true" : "false",
             sum.status == SCANNING ? "true" : "false");
        for (u32 i = 0; i < sum.left.n; i++) {
            if (i)
                put_text(&c->out, ", ");
            put_string(&c->out, sum.left.p[i]);
        }
        put_text(&c->out, "]}\n");
    }
    u64 said = hash_bytes(c->out.p + start, c->out.n - start, 0);
    if (said == view->said && !view->once)
        c->out.n = start;
    view->said = said;
    view->behind = false;
    c->waiting &= !view->once;
    client_send(c);
    free(sum.left.p);
    return true;
out:
    free(sum.left.p);
    return false;
}

static void view_start(struct view *view)
{
    struct drive *d = drive_above(view->path);
    VEC(struct part) old = { view->parts.p, view->parts.n, view->parts.cap };
    // The new ones first, so that no part_free() ends what still goes on.
    view->parts.p = NULL;
    view->parts.n = view->parts.cap = 0;
    if (d) {
        d->resting = false;
        part_add(view, d, view->path);
        if (!is_ready(d)) {
            view->parts.p[0].heard = true;
            view->parts.p[0].status = SCANNING;
        }
    }
    while (old.n)
        part_free(view, old.p[--old.n]);
    free(old.p);
    view_tell(view, false);
}

static void views_start(void)           // drives have come, gone or been read
{
    for (u32 i = 0; i < views.n; i++)
        if (!views.p[i]->status)
            view_start(views.p[i]);
}

static struct view *view_new(int fd, const char *path)
{
    struct view *view = calloc(1, sizeof *view);
    if (!view)
        die("out of memory");
    view->fd = fd;
    view->path = copy_of(path);
    PUSH(views, view);
    return view;
}

static void status_tell(struct view *view, bool late)
{
    struct client *c = client_of(view->fd);
    bool behind = false;
    u64 dirs_in_all = 0, files_in_all = 0, blind = 0, watches = 0;
    if (!c)
        return;
    for (u32 i = 0; i < drives.n; i++)
        if (drives.p[i]->link.fd >= 0 && drives.p[i]->asked && !late)
            return;                     // there is more to come
    put_text(&c->out, "{\"drives\": [");
    for (u32 i = 0; i < drives.n; i++) {
        struct drive *d = drives.p[i];
        putf(&c->out, "%s{\"path\": ", i ? ", " : "");
        put_string(&c->out, d->path);
        putf(&c->out, ", \"process\": %d, \"waiting\": %s, \"scanning\": %s"
             ", \"directories\": %llu, \"files\": %llu, \"watches\": %u"
             ", \"not followed\": %llu}",
             (int)d->pid, d->resting ? "true" : "false",
             is_ready(d) || d->resting ? "false" : "true",
             (unsigned long long)d->dirs, (unsigned long long)d->files,
             d->watches, (unsigned long long)d->blind);
        behind |= !is_ready(d) && !d->resting && d->granted != UINT32_MAX;
        dirs_in_all += d->dirs;
        files_in_all += d->files;
        watches += d->watches;
        blind += d->blind;
    }
    putf(&c->out, "], \"catching up\": %s, \"directories\": %llu, \"files\": %llu"
         ", \"watches\": %llu, \"most watches\": %u, \"not followed\": %llu}\n",
         behind ? "true" : "false", (unsigned long long)dirs_in_all,
         (unsigned long long)files_in_all, (unsigned long long)watches,
         max_watches, (unsigned long long)blind);
    c->waiting = false;
    client_send(c);
    view->deadline = -1;                // done
}

// --- the processes ---------------------------------------------------------------------

static void drive_close(struct drive *d)
{
    if (d->link.fd >= 0)
        close(d->link.fd);
    free(d->link.in.p);
    free(d->link.out.p);
    d->link = (struct client){ .fd = -1 };
    d->scanned = d->asked = false;
    d->watches = 0;
    d->dirs = d->files = d->blind = 0;
}

static void drive_stop(struct drive *d)
{
    if (d->pid)
        kill(d->pid, SIGKILL);          // it has nothing to put in order
    d->pid = 0;                         // see reap()
    drive_close(d);
}

static void reap(void)
{
    // One that hangs in the kernel ends when that lets go of it.
    int status;
    pid_t pid;
    while ((pid = waitpid(-1, &status, WNOHANG)) > 0)
        for (u32 i = 0; i < drives.n; i++)
            if (drives.p[i]->pid == pid)
                drives.p[i]->pid = 0;
}

static u32 watches_left(void)
{
    u64 used = 0;
    for (u32 i = 0; i < drives.n; i++)
        if (drives.p[i]->link.fd >= 0)
            used += drives.p[i]->scanned ? drives.p[i]->watches
                                         : drives.p[i]->granted;
    // An eighth stays free, for folders that are yet to be made in the home.
    u64 most = max_watches - max_watches / 8;
    return used < most ? (u32)(most - used) : 0;
}

static void drive_start(struct drive *d, u32 watches)
{
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0, pair))
        return;
    pid_t parent = getpid(), pid = fork();
    if (pid < 0) {
        close(pair[0]);
        close(pair[1]);
        return;
    }
    if (!pid) {
        prctl(PR_SET_PDEATHSIG, SIGKILL);
        if (getppid() != parent)
            _exit(0);
        signal(SIGTERM, SIG_DFL);
        signal(SIGINT, SIG_DFL);
        signal(SIGHUP, SIG_DFL);
        close(listener);
        listener = -1;
        close(mountinfo);
        close(pair[0]);
        while (client_count)
            close(clients[--client_count].fd);
        for (u32 i = 0; i < drives.n; i++) {
            struct drive *other = drives.p[i];
            if (other->link.fd >= 0)
                close(other->link.fd);
            if (other != d && is_path_above(d->path, other->path))
                PUSH(without, other->path);
        }
        answer_to = answer;
        max_watches = watches;
        strcpy(root_path, d->path);
        follow(pair[1]);
    }
    close(pair[1]);
    d->pid = pid;
    d->link = (struct client){ .fd = pair[0] };
    d->scanned = d->asked = false;
    d->since = now();
    d->granted = watches;
    ask_drive(d, "watch", d->path);
}

// Start the next one, if it is time.  Returns when to come back, or -1.
static double drives_start(void)
{
    double time = now(), rest = -1;
    for (u32 i = 0; i < drives.n; i++) {
        struct drive *d = drives.p[i];
        if (d->link.fd >= 0 && !d->scanned) {
            if (time - d->since < SCAN_MOST_S) {
                sooner(&rest, d->since + SCAN_MOST_S - time);
                return rest;
            }
            continue;
        }
        if (d->link.fd >= 0 || d->pid || d->resting)
            continue;
        if (time < d->not_before) {
            sooner(&rest, d->not_before - time);
            continue;
        }
        u32 watches = d->named ? max_watches : watches_left();
        if (watches < LEAST_WATCHES && !d->named) {
            d->granted = UINT32_MAX;    // no room for it: the old way will do
            continue;
        }
        d->not_before = time + 5;       // should it fail to start
        drive_start(d, watches);
        sooner(&rest, SCAN_MOST_S);
        return rest;
    }
    return rest;
}

// Compare what is there with what should be.
static void drives_plan(void)
{
    static bool started;
    mount_list mounts = { 0 }, chosen = { 0 };
    VEC(struct drive *) order = { 0 };
    bool changed = false;
    mounts_read(&mounts);
    if (mounts.n)
        qsort(mounts.p, mounts.n, sizeof *mounts.p, by_rank);
    for (u32 i = 0; i < named.n; i++) {
        struct mount *on = NULL;
        for (u32 j = 0; j < mounts.n; j++)
            if (is_path_above(mounts.p[j].path, named.p[i]) && (!on
                    || strlen(mounts.p[j].path) > strlen(on->path)))
                on = &mounts.p[j];
        if (!on || !on->good)
            continue;                   // the old way will do
        size_t skip = strlen(on->path);
        const char *rest = named.p[i] + (skip == 1 ? 0 : skip);
        struct mount m = { .id = on->id, .disk = on->disk, .path = named.p[i] };
        m.root = resize(NULL, strlen(on->root) + strlen(rest) + 2);
        sprintf(m.root, "%s%s", on->root[1] ? on->root : "", rest);
        if (!*m.root)
            strcpy(m.root, "/");
        m.good = true;
        PUSH(chosen, m);
    }
    u32 first = chosen.n;
    for (u32 i = 0; i < mounts.n; i++) {
        struct mount *m = &mounts.p[i];
        bool skip = !m->local || access(m->path, R_OK | X_OK)
            || !(every_drive || in_named(m->path));
        for (u32 j = 0; j < chosen.n && !skip; j++)
            skip = !strcmp(chosen.p[j].path, m->path)
                || (chosen.p[j].disk == m->disk
                    && is_path_above(chosen.p[j].root, m->root));
        if (!skip && chosen.n < DRIVES_MOST) {
            m->good = false;            // not among those named
            PUSH(chosen, *m);
        }
    }
    // Those named, the others, and "/" at the end.
    for (u32 i = first; i + 1 < chosen.n; i++)
        if (!strcmp(chosen.p[i].path, "/")) {
            struct mount top = chosen.p[i];
            chosen.p[i] = chosen.p[i + 1];
            chosen.p[i + 1] = top;
        }
    for (u32 i = 0; i < chosen.n; i++) {
        struct mount *m = &chosen.p[i];
        struct drive *d = drive_at(m->path);
        if (!d || d->keep || (d->id != m->id && !d->named)) {
            d = calloc(1, sizeof *d);
            if (!d)
                die("out of memory");
            *d = (struct drive){ .path = copy_of(m->path), .id = m->id,
                                 .named = m->good, .link = { .fd = -1 },
                                 .resting = started && !m->good };
            changed = true;
        }
        d->keep = true;
        PUSH(order, d);
    }
    for (u32 i = 0; i < drives.n; i++)
        changed |= !drives.p[i]->keep;
    if (changed) {
        VEC(struct drive *) old = { drives.p, drives.n, drives.cap };
        drives.p = order.p;
        drives.n = order.n;
        drives.cap = order.cap;
        // All views begin anew, before anything that they refer to is gone.
        for (u32 i = 0; i < old.n; i++)
            if (!old.p[i]->keep)
                drive_stop(old.p[i]);
        for (u32 i = 0; i < drives.n; i++)
            if (drives.p[i]->granted == UINT32_MAX)
                drives.p[i]->granted = 0;       // there may be room now
        views_start();
        for (u32 i = 0; i < old.n; i++)
            if (!old.p[i]->keep) {
                free(old.p[i]->path);
                free(old.p[i]);
            }
        free(old.p);
    } else {
        free(order.p);
    }
    for (u32 i = 0; i < drives.n; i++)
        drives.p[i]->keep = false;
    for (u32 i = 0; i < first; i++)
        free(chosen.p[i].root);
    free(chosen.p);
    mounts_free(&mounts);
    started = true;
}

// --- what they say ---------------------------------------------------------------------------

struct heard {
    char *path, *status;
    u64 bytes, watches, dirs, files, blind;
    bool watching, partial, scanning, error, has_watches;
    VEC(char *) left;
};

// One line of the kind that answer() and put_row() write.
static bool hear(const char *line, char *space, struct heard *h)
{
    char *key = space, *to = space + 64;
    const char *at = skip_space(line);
    if (*at++ != '{')
        return false;
    while (*(at = skip_space(at)) != '}') {
        const char *end;
        if (*at == ',')
            at = skip_space(at + 1);
        end = *at == '"' ? strchr(at + 1, '"') : NULL;
        if (!end || end - at > 60 || !(at = get_string(at, key)))
            return false;
        at = skip_space(at);
        if (*at != ':')
            return false;
        at = skip_space(at + 1);
        if (*at == '"') {
            char **where = !strcmp(key, "path") ? &h->path
                         : !strcmp(key, "status") ? &h->status : NULL;
            if (!(at = get_string(at, to)))
                return false;
            h->error |= !strcmp(key, "error");
            if (where)
                *where = to;
            to += strlen(to) + 1;
        } else if (*at == '[' && !strcmp(key, "other disks")) {
            for (at = skip_space(at + 1); *at == '"';) {
                if (!(at = get_string(at, to)))
                    return false;
                PUSH(h->left, to);
                to += strlen(to) + 1;
                at = skip_space(at);
                if (*at == ',')
                    at = skip_space(at + 1);
            }
            if (*at++ != ']')
                return false;
        } else {
            const char *digits = at;
            u64 value = *at == 't' ? 1 : number(&digits);
            if (!strcmp(key, "bytes"))
                h->bytes = value;
            else if (!strcmp(key, "partial"))
                h->partial = value;
            else if (!strcmp(key, "scanning"))
                h->scanning = value;
            else if (!strcmp(key, "watching"))
                h->watching = value;
            else if (!strcmp(key, "directories"))
                h->dirs = value;
            else if (!strcmp(key, "files"))
                h->files = value;
            else if (!strcmp(key, "not followed"))
                h->blind = value;
            else if (!strcmp(key, "watches")) {
                h->watches = value;
                h->has_watches = true;
            }
            if (!(at = skip_value(at, to)))
                return false;
        }
    }
    return true;
}

static void drive_said(struct drive *d, const char *line)
{
    char *space = resize(NULL, strlen(line) * 2 + 128);
    struct heard h = { 0 };
    bool ready = is_ready(d);
    if (!hear(line, space, &h))
        goto out;
    if (h.has_watches) {
        d->watches = (u32)h.watches;
        d->dirs = h.dirs;
        d->files = h.files;
        d->blind = h.blind;
        d->asked = false;
    }
    if (!h.path)
        goto out;
    u8 status = UNKNOWN;
    for (u8 i = 0; h.status && !h.error && i < UNKNOWN; i++)
        if (!strcmp(h.status, STATUS[i]))
            status = i;
    if (h.status && !strcmp(h.status, "partial"))
        status = EXACT;
    if (h.scanning)
        status = SCANNING;
    if (h.watching && !strcmp(h.path, d->path) && status != UNKNOWN) {
        d->scanned = status != SCANNING;
        if (d->scanned != ready) {
            d->failures = d->scanned ? 0 : d->failures;
            d->asked = d->scanned;
            if (d->scanned)
                ask_drive(d, "status", NULL);   // how many watches are left?
            views_start();
            goto out;
        }
    }
    for (u32 i = views.n; i--;) {
        struct view *view = views.p[i];
        struct part *part = view->once == !h.watching && !view->status
                          ? part_at(view, h.path) : NULL;
        if (!part || part->drive != d)
            continue;
        part->heard = true;
        part->status = status;
        part->bytes = status < SCANNING ? h.bytes : 0;
        part->partial = h.partial;
        left_free(part);
        for (u32 j = 0; j < h.left.n; j++)
            PUSH(part->left, copy_of(h.left.p[j]));
        for (u32 j = 0; j < h.left.n; j++) {    // `part` may move from here on
            struct drive *in_it = drive_at(h.left.p[j]);
            if (in_it)
                in_it->resting = false;
            if (in_it && is_ready(in_it) && in_it != d
                    && !part_at(view, h.left.p[j]))
                part_add(view, in_it, h.left.p[j]);
        }
        if (view_tell(view, false) && view->once)
            view_drop(i);
    }
out:
    free(h.left.p);
    free(space);
}

static bool drive_talk(struct drive *d, short what)     // false if it is gone
{
    static char data[16384];
    struct buffer *in = &d->link.in;
    char *end;
    if (what & POLLOUT && !client_send(&d->link))
        return false;
    if (!(what & (POLLIN | POLLHUP | POLLERR)))
        return true;
    ssize_t size = recv(d->link.fd, data, sizeof data, MSG_DONTWAIT);
    if (!size || (size < 0 && errno != EAGAIN && errno != EINTR))
        return false;
    if (size > 0)
        put(in, data, (size_t)size);
    size_t start = 0;
    while (start < in->n
           && (end = memchr(in->p + start, '\n', in->n - start))) {
        *end = 0;
        size_t next = (size_t)(end - in->p) + 1;
        drive_said(d, in->p + start);
        start = next;
    }
    memmove(in->p, in->p + start, in->n - start);
    in->n -= start;
    if (!in->n) {
        free(in->p);
        *in = (struct buffer){ 0 };
    }
    return true;
}

// --- those who ask ------------------------------------------------------------------------------

static void drives_answer(struct client *c, struct buffer *b, const char *line)
{
    struct request r = read_request(line);
    if (!r.good) {
        put_error(b, "not a JSON object");
    } else if (r.ask && !strcmp(r.ask, "status")) {
        struct view *view = view_new(c->fd, "");
        view->once = view->status = c->waiting = true;
        view->deadline = now() + ANSWER_S;
        for (u32 i = 0; i < drives.n; i++)
            if (drives.p[i]->link.fd >= 0) {
                drives.p[i]->asked = true;
                ask_drive(drives.p[i], "status", NULL);
            }
    } else if (!r.path || r.path[0] != '/') {
        put_error(b, "path has to be absolute");
    } else if (r.ask && !strcmp(r.ask, "release")) {
        // It is about to be unmounted, which fails while somebody reads there.
        struct drive *d = drive_at(r.path);
        bool there = d && !d->named;
        if (there) {
            pid_t pid = d->pid;
            drive_stop(d);
            // Only once it has ended is nothing open there any more.
            for (int i = 0; pid && i < 200 && waitpid(pid, NULL, WNOHANG) != pid;
                    i++)
                usleep(1000);
            d->not_before = now() + RELEASED_S;
            d->resting = true;                  // if it stays, and until asked
            views_start();
        }
        putf(b, "{\"released\": %s}\n", there ? "true" : "false");
    } else if (r.ask && (!strcmp(r.ask, "total") || !strcmp(r.ask, "watch"))) {
        bool once = !strcmp(r.ask, "total");
        struct view *view = NULL;
        u32 count = 0;
        for (u32 i = 0; i < views.n && !once; i++)
            if (views.p[i]->fd == c->fd && !views.p[i]->once) {
                count++;
                if (!strcmp(views.p[i]->path, r.path))
                    view = views.p[i];
            }
        if (count >= MAX_ROWS && !view) {
            put_error(b, "too many folders to watch");
        } else {
            if (!view)
                view = view_new(c->fd, r.path);
            view->said = 0;
            view->once = c->waiting = once;
            view->deadline = now() + ANSWER_S;
            view_start(view);
            if (once && !c->waiting)            // it was said already
                view_drop(views.n - 1);
        }
    } else if (r.ask && !strcmp(r.ask, "forget")) {
        for (u32 i = views.n; i--;)
            if (views.p[i]->fd == c->fd && !views.p[i]->once
                    && !strcmp(views.p[i]->path, r.path))
                view_drop(i);
    } else {
        put_error(b, "ask for total, watch, forget, release or status");
    }
    free(r.space);
}

static void drives_client_gone(int fd)
{
    for (u32 i = views.n; i--;)
        if (views.p[i]->fd == fd)
            view_drop(i);
}

static double views_due(void)
{
    double time = now(), rest = -1;
    for (u32 i = views.n; i--;) {
        struct view *view = views.p[i];
        if (view->status) {
            status_tell(view, time >= view->deadline);
            if (view->deadline < 0) {
                view_drop(i);
                continue;
            }
        } else if (view->behind) {
            view_tell(view, false);
        } else if (view->once && time >= view->deadline) {
            view_tell(view, true);
            view_drop(i);
            continue;
        }
        if (view->once)
            sooner(&rest, view->deadline - time);
    }
    return rest;
}

static void drives_main(void)
{
    struct pollfd fds[2 + MAX_CLIENTS + 2 * DRIVES_MOST];
    prctl(PR_SET_THP_DISABLE, 1, 0, 0, 0);
    if (getrandom(seed, sizeof seed, 0) != sizeof seed)
        seed[0] = (u64)getpid() * 0x9e3779b97f4a7c15ull;
    for (u32 i = 0; i < named.n; i++) {
        char full[PATH_MAX];
        if (!realpath(named.p[i], full))
            die("not a folder: %s", named.p[i]);
        free(named.p[i]);
        named.p[i] = copy_of(full);
    }
    if (chdir("/"))
        die("/: %s", strerror(errno));
    signal(SIGPIPE, SIG_IGN);
    answer_to = drives_answer;
    client_gone = drives_client_gone;
    mountinfo = open("/proc/self/mountinfo", O_RDONLY | O_CLOEXEC);
    drives_plan();
    for (;;) {
        double rest = drives_start(), later = views_due();
        if (later >= 0)
            sooner(&rest, later);
        struct timespec limit = { (time_t)(rest > 0 ? rest : 0), 0 };
        limit.tv_nsec = (long)((rest > 0 ? rest - (double)limit.tv_sec : 0)
                               * 1e9);
        u32 count = client_count, more = 0;
        struct drive *whose[DRIVES_MOST];
        fds[0] = (struct pollfd){ .fd = listener, .events = POLLIN };
        fds[1] = (struct pollfd){ .fd = mountinfo, .events = POLLPRI };
        for (u32 i = 0; i < count; i++)
            fds[2 + i] = (struct pollfd){ .fd = clients[i].fd, .events =
                (short)(clients[i].out.n ? POLLOUT : POLLIN) };
        for (u32 i = 0; i < drives.n && more < DRIVES_MOST; i++)
            if (drives.p[i]->link.fd >= 0) {
                struct client *link = &drives.p[i]->link;
                fds[2 + count + more] = (struct pollfd){ .fd = link->fd,
                    .events = (short)(POLLIN | (link->out.n ? POLLOUT : 0)) };
                whose[more++] = drives.p[i];
            }
        if (ppoll(fds, 2 + count + more, rest < 0 ? NULL : &limit, NULL) < 0)
            continue;
        for (u32 i = 0; i < more; i++)
            if (fds[2 + count + i].revents
                    && !drive_talk(whose[i], fds[2 + count + i].revents)) {
                // It ended.  Try again, but not again and again.
                struct drive *d = whose[i];
                double wait = 5.0 * (double)(1u << (d->failures < 9
                                                    ? d->failures : 9));
                d->failures++;
                drive_stop(d);
                d->not_before = now() + wait;
                views_start();
            }
        reap();
        for (u32 i = count; i--;)
            if (fds[2 + i].revents
                    && !client_talk(&clients[i], fds[2 + i].revents))
                client_close(i);
        if (fds[0].revents)
            client_accept();
        if (fds[1].revents)
            drives_plan();
    }
}
