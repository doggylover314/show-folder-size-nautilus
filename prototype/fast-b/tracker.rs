// rustc --edition=2021 -O tracker.rs -o tracker-rs
// Standalone alternative. Integer arena indices, packed name + tags and
// on-demand reduction of directory totals. No external crates.
use std::fmt::Write as _;
use std::os::{
    fd::{AsRawFd, FromRawFd},
    unix::{
        ffi::OsStrExt,
        fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
        net::{UnixListener, UnixStream},
    },
};
use std::{
    collections::{HashMap, VecDeque},
    env,
    ffi::{CString, OsStr, OsString},
    fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, AtomicI32, Ordering},
    time::{Duration, Instant},
};
#[repr(C)]
#[derive(Clone, Copy)]
struct Poll {
    fd: i32,
    events: i16,
    revents: i16,
}
extern "C" {
    fn poll(p: *mut Poll, n: usize, ms: i32) -> i32;
    fn inotify_init1(flags: i32) -> i32;
    fn inotify_add_watch(fd: i32, path: *const std::ffi::c_char, mask: u32) -> i32;
    fn inotify_rm_watch(fd: i32, wd: i32) -> i32;
    fn faccessat(fd: i32, path: *const std::ffi::c_char, mode: i32, flags: i32) -> i32;
    fn shutdown(fd: i32, how: i32) -> i32;
    fn getuid() -> u32;
    fn umask(mask: u32) -> u32;
    fn signal(sig: i32, handler: extern "C" fn(i32)) -> usize;
}
static LISTENER: AtomicI32 = AtomicI32::new(-1);
static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn stop(_: i32) {
    STOP.store(true, Ordering::Relaxed);
    // Wake poll even when the signal arrives just before the syscall.
    let fd = LISTENER.load(Ordering::Relaxed);
    if fd >= 0 {
        unsafe {
            shutdown(fd, 2);
        }
    }
}
fn stopped() -> bool {
    STOP.load(Ordering::Relaxed)
}
type Id = u32;
const ROOT: Id = 1;
const DEAD: u32 = u32::MAX;
#[derive(Default)]
struct Node {
    data: Box<[u8]>,
    ino: u64,
    own: u64,
    hi: u32,
    parent: Id,
    child: Id,
    next: Id,
    wd: i32,
    len: u16,
    bad: bool,
    blind: bool,
    mount: bool,
    queued: bool,
    deep: bool,
    linked: bool,
}
impl Node {
    fn name(&self) -> &[u8] {
        &self.data[..self.len as usize]
    }
    fn tags(&self) -> impl Iterator<Item = u16> + '_ {
        self.data[self.len as usize..]
            .chunks_exact(2)
            .map(|a| u16::from_ne_bytes([a[0], a[1]]))
    }
    fn size(&self) -> u128 {
        (self.hi as u128) << 64 | self.own as u128
    }
}
fn notifier() -> io::Result<fs::File> {
    let fd = unsafe { inotify_init1(0o2004000) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { fs::File::from_raw_fd(fd) })
}
struct Tree {
    root: PathBuf,
    mounts: Vec<PathBuf>,
    nodes: Vec<Node>,
    free: Id,
    queue: VecDeque<Id>,
    watch: HashMap<i32, Id>,
    fd: fs::File,
    limit: usize,
    dev: u64,
    present: bool,
    blind: u32,
    dirs: u32,
    files: u64,
    changed: [u64; 512],
    link_work: bool,
    collect: bool,
    sweeps: Vec<f64>,
    events: u64,
    overflows: u64,
    rechecks: u64,
    reads: u64,
    names: u64,
}
impl std::ops::Index<Id> for Tree {
    type Output = Node;
    fn index(&self, i: Id) -> &Node {
        &self.nodes[i as usize]
    }
}
impl std::ops::IndexMut<Id> for Tree {
    fn index_mut(&mut self, i: Id) -> &mut Node {
        &mut self.nodes[i as usize]
    }
}
impl Tree {
    fn new(root: PathBuf, limit: usize) -> io::Result<Self> {
        let mut t = Self {
            mounts: vec![],
            root,
            limit,
            nodes: vec![Node::default()],
            free: 0,
            queue: VecDeque::new(),
            watch: HashMap::new(),
            fd: notifier()?,
            dev: 0,
            present: false,
            blind: 0,
            dirs: 0,
            files: 0,
            changed: [0; 512],
            link_work: false,
            collect: false,
            sweeps: vec![],
            events: 0,
            overflows: 0,
            rechecks: 0,
            reads: 0,
            names: 0,
        };
        t.sweep()?;
        Ok(t)
    }
    fn sweep(&mut self) -> io::Result<()> {
        let start = Instant::now();
        self.fd = notifier()?;
        self.mounts.clear();
        let mut info = Vec::new();
        fs::File::open("/proc/self/mountinfo")?
            .take(16 << 20)
            .read_to_end(&mut info)?;
        if info.len() == 16 << 20 {
            return Err(io::ErrorKind::InvalidData.into());
        }
        for line in info.split(|&x| x == 10) {
            let Some(mut name) = line.split(|&x| x == 32).nth(4) else {
                continue;
            };
            let mut buf = vec![];
            while !name.is_empty() {
                if name[0] == 92
                    && name.len() >= 4
                    && name[1] <= b'3'
                    && name[1..4].iter().all(|b| (b'0'..=b'7').contains(b))
                {
                    buf.push((name[1] - 48) * 64 + (name[2] - 48) * 8 + name[3] - 48);
                    name = &name[4..];
                } else {
                    buf.push(name[0]);
                    name = &name[1..];
                }
            }
            let path = Path::new(OsStr::from_bytes(&buf));
            if path != self.root && path.starts_with(&self.root) {
                self.mounts.push(path.to_owned());
            }
        }
        self.watch.clear();
        self.nodes.truncate(1);
        self[0].child = 0;
        self.free = 0;
        self.queue.clear();
        self.dirs = 0;
        self.files = 0;
        self.blind = 0;
        self.collect = true;
        self.changed.fill(0);
        self.link_work = false;
        self.create(0, b"", 0);
        self.flush();
        if self.sweeps.len() < 128 {
            self.sweeps.push(start.elapsed().as_secs_f64());
        }
        Ok(())
    }
    fn enqueue(&mut self, id: Id, deep: bool) {
        let d = &mut self[id];
        d.deep |= deep;
        if !d.queued {
            d.queued = true;
            self.queue.push_back(id);
        }
    }
    fn create(&mut self, parent: Id, name: &[u8], ino: u64) -> Id {
        let id = if self.free != 0 {
            let i = self.free;
            self.free = self[i].next;
            i
        } else {
            if self.nodes.len() > 2_000_000 {
                std::process::exit(1);
            }
            self.nodes.push(Node::default());
            (self.nodes.len() - 1) as Id
        };
        self[id] = Node {
            parent,
            ino,
            len: name.len() as u16,
            data: name.into(),
            next: self[parent].child,
            ..Default::default()
        };
        self[parent].child = id;
        self.dirs += 1;
        self.enqueue(id, false);
        id
    }
    fn path(&self, mut id: Id) -> PathBuf {
        let mut names = Vec::new();
        while id != ROOT {
            names.push(self[id].name());
            id = self[id].parent;
        }
        let mut p = self.root.clone();
        for n in names.into_iter().rev() {
            p.push(OsStr::from_bytes(n));
        }
        p
    }
    fn detach(&mut self, id: Id, remove: bool) {
        let wd = self[id].wd;
        if wd != 0 {
            self.watch.remove(&wd);
            self[id].wd = 0;
            if remove {
                unsafe {
                    inotify_rm_watch(self.fd.as_raw_fd(), wd);
                }
            }
        }
    }
    fn attach(&mut self, id: Id, p: &str) {
        if self[id].wd == 0 && self.watch.len() >= self.limit {
            return;
        }
        let name = CString::new(p).unwrap();
        let wd = unsafe { inotify_add_watch(self.fd.as_raw_fd(), name.as_ptr(), 0x01000fc6) };
        if wd == self[id].wd {
            return;
        }
        self.detach(id, true);
        if wd > 0 {
            if let Some(old) = self.watch.insert(wd, id) {
                self[old].wd = 0;
                self.enqueue(self[old].parent.max(ROOT), false);
            }
            self[id].wd = wd;
        }
    }
    fn forget(&mut self, id: Id) {
        let n = &self.nodes[id as usize];
        self.files -= n.tags().count() as u64;
        self.blind -= n.blind as u32;
        if n.linked {
            for t in n.tags().filter(|t| t & 32768 != 0) {
                self.changed[((t & 32767) >> 6) as usize] |= 1 << (t & 63);
                self.link_work = true;
            }
        }
    }
    fn release(&mut self, id: Id) {
        self[id] = Node {
            next: self.free,
            ..Default::default()
        };
        self.free = id;
    }
    fn discard(&mut self, id: Id) {
        let mut todo = vec![id];
        while let Some(i) = todo.pop() {
            let mut c = self[i].child;
            while c != 0 {
                todo.push(c);
                c = self[c].next;
            }
            self.forget(i);
            self.detach(i, true);
            self.dirs -= 1;
            if self[i].queued {
                self[i].parent = DEAD;
            } else {
                self.release(i);
            }
        }
    }
    fn scan(&mut self, id: Id) {
        let path = self.path(id);
        let mut deep = std::mem::take(&mut self[id].deep);
        let mut old = Vec::new();
        let mut c = self[id].child;
        while c != 0 {
            old.push(c);
            c = self[c].next;
        }
        old.sort_unstable_by_key(|&i| self[i].name());
        let mut seen = vec![false; old.len()];
        let mut data = self[id].name().to_vec();
        let mut sum = 0u128;
        let (mut bad, mut blind, mut mount, mut linked) = (false, false, false, false);
        let result = (|| -> io::Result<()> {
            if self.mounts.contains(&path) {
                mount = true;
                self.detach(id, true);
                return Ok(());
            }
            let file = fs::OpenOptions::new()
                .read(true)
                .custom_flags(0o600000)
                .open(&path)?;
            let meta = file.metadata()?;
            if id == ROOT {
                self.dev = meta.dev();
                self.present = true;
            }
            if meta.dev() != self.dev {
                mount = true;
                self.detach(id, true);
                return Ok(());
            }
            if self[id].ino != meta.ino() {
                self[id].ino = meta.ino();
                deep = true;
                if id != ROOT {
                    self.enqueue(self[id].parent, false);
                }
            }
            let fd = file.as_raw_fd();
            let proc = format!("/proc/self/fd/{fd}");
            self.attach(id, &proc);
            blind = self[id].wd == 0;
            let searchable = unsafe { faccessat(fd, c".".as_ptr(), 1, 0) } == 0;
            self.reads += 1;
            use std::os::unix::fs::DirEntryExt;
            for e in fs::read_dir(proc)? {
                let e = e?;
                if !searchable {
                    bad = true;
                    break;
                }
                if matches!(e.file_type(),Ok(k) if k.is_dir()) {
                    let s = e.file_name();
                    let ino = e.ino();
                    match old.binary_search_by(|&i| self[i].name().cmp(s.as_bytes())) {
                        Ok(j) => {
                            let i = old[j];
                            seen[j] = true;
                            let refresh = deep || self[i].ino != ino;
                            if refresh || self[i].wd == 0 && !self[i].mount && !self[i].blind {
                                self.enqueue(i, refresh);
                            }
                        }
                        Err(_) => {
                            self.create(id, s.as_bytes(), ino);
                        }
                    }
                } else {
                    self.names += 1;
                    match e.metadata() {
                        Ok(s) if !s.is_dir() => {
                            if data.len() > 1 << 27 {
                                bad = true;
                                continue;
                            }
                            let tag = ((s.ino() ^ (s.ino() >> 32)) & 32767) as u16;
                            let multi = s.nlink() > 1;
                            linked |= multi;
                            data.extend_from_slice(&(tag | ((multi as u16) << 15)).to_ne_bytes());
                            sum += s.len() as u128;
                        }
                        Ok(_) => self.enqueue(id, false),
                        Err(e) => bad |= e.kind() != io::ErrorKind::NotFound,
                    }
                }
            }
            Ok(())
        })();
        if result.is_err() {
            bad = true;
            if id == ROOT {
                self.present = fs::symlink_metadata(&path).is_ok_and(|m| m.is_dir());
                if !self.present {
                    self.detach(id, true);
                }
            }
        }
        // Discarding a child releases its name. Finish all searches by
        // name first, then unlink the vanished children by stable ID.
        let mut removed: Vec<_> = old
            .into_iter()
            .zip(seen)
            .filter_map(|(k, found)| (!found).then_some(k))
            .collect();
        removed.sort_unstable();
        let mut prev = 0;
        c = self[id].child;
        while c != 0 {
            let next = self[c].next;
            if removed.binary_search(&c).is_ok() {
                if prev == 0 {
                    self[id].child = next;
                } else {
                    self[prev].next = next;
                }
                self.discard(c);
            } else {
                prev = c;
            }
            c = next;
        }
        // A linked entry can disappear while reconciling a different
        // hard link in the same directory. Preserve the old tags as well.
        if self.collect || self[id].data.as_ref() != data.as_slice() {
            self.forget(id);
            if linked {
                for a in data[self[id].len as usize..].chunks_exact(2) {
                    let tag = u16::from_ne_bytes([a[0], a[1]]);
                    if tag & 32768 != 0 {
                        self.changed[((tag & 32767) >> 6) as usize] |= 1 << (tag & 63);
                        self.link_work = true;
                    }
                }
            }
        } else {
            self.files -= self[id].tags().count() as u64;
            self.blind -= self[id].blind as u32;
        }
        self.files += ((data.len() - self[id].len as usize) / 2) as u64;
        if self.files >= 1 << 28 {
            std::process::exit(1);
        }
        self.blind += blind as u32;
        let d = &mut self[id];
        d.data = data.into_boxed_slice();
        d.own = sum as u64;
        d.hi = (sum >> 64) as u32;
        d.bad = bad;
        d.blind = blind;
        d.mount = mount;
        d.linked = linked;
    }
    fn work(&mut self) {
        while !stopped() {
            let Some(i) = self.queue.pop_front() else {
                break;
            };
            if self[i].parent == DEAD {
                self.release(i);
            } else {
                self[i].queued = false;
                self.scan(i);
            }
        }
    }
    fn flush(&mut self) {
        self.work();
        for _ in 0..2 {
            if !self.link_work || stopped() {
                break;
            }
            for k in 1..self.nodes.len() as Id {
                if self[k]
                    .tags()
                    .any(|t| self.changed[((t & 32767) >> 6) as usize] & (1 << (t & 63)) != 0)
                {
                    self.enqueue(k, false);
                }
            }
            self.changed.fill(0);
            self.link_work = false;
            self.collect = false;
            self.work();
        }
        self.collect = true;
    }
    fn drain(&mut self) -> io::Result<bool> {
        let mut buf = [0; 32768];
        for _ in 0..64 {
            let n = match self.fd.read(&mut buf) {
                Ok(n) => n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(false),
                Err(e) => return Err(e),
            };
            let mut p = 0;
            while p + 16 <= n {
                let word = |i| u32::from_ne_bytes(buf[p + i..p + i + 4].try_into().unwrap());
                let wd = word(0) as i32;
                let mask = word(4);
                let len = word(12) as usize;
                p += 16 + len;
                self.events += 1;
                if mask & 0x4000 != 0 {
                    self.overflows += 1;
                    self.sweep()?;
                    return Ok(true);
                }
                let Some(&i) = self.watch.get(&wd) else {
                    continue;
                };
                if mask & 0x8000 != 0 {
                    self.detach(i, false);
                }
                if mask & 0xac00 != 0 {
                    self.enqueue(self[i].parent.max(ROOT), false);
                    self.enqueue(i, true);
                } else {
                    self.enqueue(i, len == 0);
                    if len > 0 && mask & 0x40000004 == 0x40000004 {
                        let name = buf[p - len..p].split(|&x| x == 0).next().unwrap();
                        if let Some(k) = self.child(i, name) {
                            self.enqueue(k, true);
                        }
                    }
                }
            }
        }
        Ok(true)
    }
    fn catchup(&mut self) -> io::Result<bool> {
        let refresh = match fs::symlink_metadata(&self.root) {
            Ok(m) if m.is_dir() => {
                m.ino() != self[ROOT].ino || m.dev() != self.dev || !self.present
            }
            _ => self.present,
        };
        if refresh {
            self.enqueue(ROOT, true);
        }
        let start = Instant::now();
        loop {
            if !self.drain()? && self.queue.is_empty() && !self.link_work {
                return Ok(false);
            }
            self.flush();
            if start.elapsed().as_millis() >= 25 || stopped() {
                return Ok(true);
            }
        }
    }
    fn child(&self, id: Id, name: &[u8]) -> Option<Id> {
        let mut c = self[id].child;
        while c != 0 {
            if self[c].name() == name {
                return Some(c);
            }
            c = self[c].next;
        }
        None
    }
    fn lookup(&self, path: &[u8]) -> Option<Id> {
        if !self.present {
            return None;
        }
        let mut i = ROOT;
        for name in Path::new(OsStr::from_bytes(path))
            .strip_prefix(&self.root)
            .ok()?
        {
            i = self.child(i, name.as_bytes())?;
        }
        Some(i)
    }
}

fn quote(out: &mut String, bytes: &[u8]) {
    out.push('"');
    for chunk in bytes.utf8_chunks() {
        for c in chunk.valid().chars() {
            match c {
                '"' | '\\' => {
                    out.push('\\');
                    out.push(c);
                }
                '\0'..='\x1f' => write!(out, "\\u{:04x}", c as u32).unwrap(),
                _ => out.push(c),
            }
        }
        for b in chunk.invalid() {
            write!(out, "\\udc{b:02x}").unwrap();
        }
    }
    out.push('"');
}

struct Parser<'a> {
    s: &'a [u8],
    ask: Vec<u8>,
    path: Vec<u8>,
}
impl Parser<'_> {
    fn pop(&mut self) -> Option<u8> {
        let (&b, rest) = self.s.split_first()?;
        self.s = rest;
        Some(b)
    }
    fn eat(&mut self, b: u8) -> bool {
        if self.s.first() == Some(&b) {
            self.s = &self.s[1..];
            true
        } else {
            false
        }
    }
    fn ws(&mut self) {
        while matches!(self.s.first(), Some(b' ' | b'\t' | b'\r' | b'\n')) {
            self.s = &self.s[1..];
        }
    }
    fn hex(&mut self) -> Option<u32> {
        let mut c = 0;
        for _ in 0..4 {
            c = c * 16 + (self.pop()? as char).to_digit(16)?;
        }
        Some(c)
    }
    fn string(&mut self) -> Option<Vec<u8>> {
        if !self.eat(b'"') {
            return None;
        }
        let mut s = vec![];
        while s.len() < 4096 {
            match self.pop()? {
                b'"' => return Some(s),
                0..=31 => return None,
                b'\\' => match self.pop()? {
                    b'u' => {
                        let mut c = self.hex()?;
                        if c == 0 {
                            return None;
                        }
                        if (0xdc80..=0xdcff).contains(&c) {
                            s.push(c as u8);
                            continue;
                        }
                        if (0xd800..=0xdbff).contains(&c) {
                            if !self.eat(b'\\') || !self.eat(b'u') {
                                return None;
                            }
                            let b = self.hex()?;
                            if !(0xdc00..=0xdfff).contains(&b) {
                                return None;
                            }
                            c = 65536 + (c - 0xd800) * 1024 + b - 0xdc00;
                        }
                        s.extend_from_slice(char::from_u32(c)?.encode_utf8(&mut [0; 4]).as_bytes());
                    }
                    b @ (b'"' | b'/' | b'\\') => s.push(b),
                    b'b' => s.push(8),
                    b'f' => s.push(12),
                    b'r' => s.push(13),
                    b't' => s.push(9),
                    b'n' => s.push(10),
                    _ => return None,
                },
                b => s.push(b),
            }
        }
        None
    }
    fn digits(&mut self) -> Option<()> {
        let n = self.s.len();
        while self.s.first().is_some_and(u8::is_ascii_digit) {
            self.s = &self.s[1..];
        }
        (n > self.s.len()).then_some(())
    }
    fn value(&mut self, depth: u8) -> Option<()> {
        if depth > 32 {
            return None;
        }
        self.ws();
        match self.s.first()? {
            b'{' | b'[' => {
                let obj = self.pop()? == b'{';
                let end = if obj { b'}' } else { b']' };
                self.ws();
                if self.eat(end) {
                    return Some(());
                }
                loop {
                    let key = if obj {
                        let k = self.string()?;
                        self.ws();
                        if !self.eat(b':') {
                            return None;
                        }
                        self.ws();
                        k
                    } else {
                        vec![]
                    };
                    if depth == 0 && (key == b"ask" || key == b"path") {
                        let v = if self.s.starts_with(b"\"") {
                            self.string()?
                        } else {
                            self.value(depth + 1)?;
                            vec![]
                        };
                        if key == b"ask" {
                            self.ask = v;
                        } else {
                            self.path = v;
                        }
                    } else {
                        self.value(depth + 1)?;
                    }
                    self.ws();
                    if self.eat(end) {
                        break;
                    }
                    if !self.eat(b',') {
                        return None;
                    }
                    self.ws();
                }
            }
            b'"' => {
                self.string()?;
            }
            _ => {
                for k in ["true", "null", "false"] {
                    if let Some(tail) = self.s.strip_prefix(k.as_bytes()) {
                        self.s = tail;
                        return Some(());
                    }
                }
                self.eat(b'-');
                if !self.eat(b'0') {
                    self.digits()?;
                }
                if self.eat(b'.') {
                    self.digits()?;
                }
                if self.eat(b'e') || self.eat(b'E') {
                    if !self.eat(b'+') {
                        self.eat(b'-');
                    }
                    self.digits()?;
                }
            }
        }
        Some(())
    }
}
const MAX: usize = 64 << 20;
impl Tree {
    fn answer(&self, line: &[u8], busy: bool) -> Option<String> {
        std::str::from_utf8(line).ok()?;
        let mut p = Parser {
            s: line,
            ask: vec![],
            path: vec![],
        };
        p.value(0)?;
        p.ws();
        if !p.s.is_empty() {
            return None;
        }
        if p.ask == b"status" {
            return Some(format!(
                r#"{{"catching up":{busy},"present":{},"directories":{},"files":{},"watches":{},"not followed":{},"overflows":{},"re-checks":{},"events":{},"names looked at":{},"directories read":{},"sweeps":{:?}}}"#,
                self.present,
                self.dirs,
                self.files,
                self.watch.len(),
                self.blind,
                self.overflows,
                self.rechecks,
                self.events,
                self.names,
                self.reads,
                self.sweeps
            ));
        }
        let id = self.lookup(&p.path)?;
        let all = p.ask == b"totals";
        if !all && p.ask != b"total" {
            return None;
        }
        let mut out = String::new();
        if all {
            write!(out, r#"{{"catching up":{busy},"totals":{{"#).ok()?;
        } else {
            out.push_str(r#"{"path":"#);
            quote(&mut out, &p.path);
            out.push_str(r#","other disks":["#);
        }
        // Post-order traversal needs storage proportional only to depth.
        let mut up = self[id].parent;
        let mut above = false;
        while up != 0 {
            above |= self[up].blind;
            up = self[up].parent;
        }
        let frame = |i: Id, a: bool| {
            let d = &self[i];
            (i, d.child, d.size(), d.bad, d.blind, a)
        };
        let mut stack = vec![frame(id, above)];
        let mut comma = false;
        while let Some(&mut (i, c, size, bad, blind, ancestor)) = stack.last_mut() {
            if c != 0 {
                stack.last_mut()?.1 = self[c].next;
                stack.push(frame(c, ancestor || self[i].blind));
                continue;
            }
            stack.pop();
            if all || self[i].mount {
                if comma {
                    out.push(',');
                }
                comma = true;
                quote(&mut out, self.path(i).as_os_str().as_bytes());
                if all {
                    write!(
                        out,
                        ":[{size},{},{},0]",
                        bad as u8,
                        (blind || ancestor) as u8
                    )
                    .ok()?;
                }
                if out.len() > MAX {
                    return None;
                }
            }
            if let Some(parent) = stack.last_mut() {
                parent.2 += size;
                parent.3 |= bad;
                parent.4 |= blind;
            } else if all {
                out.push_str("}}");
            } else {
                let state = if busy {
                    "catching up"
                } else if blind || ancestor {
                    "not followed"
                } else if bad {
                    "partial"
                } else {
                    "exact"
                };
                write!(
                    out,
                    r#"],"bytes":{size},"status":"{state}","partial":{bad}}}"#
                )
                .ok()?;
            }
        }
        Some(out)
    }
}

struct Client {
    stream: UnixStream,
    input: Vec<u8>,
    output: String,
    pos: usize,
}
impl Client {
    fn serve(&mut self, flags: i16, t: &mut Tree, used: &mut usize) -> io::Result<bool> {
        if flags & 1 != 0 {
            let mut bytes = [0; 8192];
            let n = self.stream.read(&mut bytes)?;
            if n == 0 {
                return Ok(false);
            }
            self.input.extend_from_slice(&bytes[..n]);
        }
        for _ in 0..16 {
            if !self.output.is_empty() {
                match self.stream.write(&self.output.as_bytes()[self.pos..]) {
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(true),
                    Ok(0) => return Ok(false),
                    n => self.pos += n?,
                }
                if self.pos < self.output.len() {
                    return Ok(true);
                }
                *used -= self.output.len();
                self.output = String::new();
                self.pos = 0;
            }
            let Some(k) = self.input.iter().position(|&b| b == 10) else {
                return Ok(self.input.len() < 65536);
            };
            let busy = t.catchup()?;
            self.output = t
                .answer(&self.input[..k], busy)
                .unwrap_or_else(|| r#"{"error":"invalid request or unknown folder"}"#.into());
            self.output.push('\n');
            self.input.drain(..=k);
            *used += self.output.len();
            if *used > 2 * MAX {
                return Ok(false);
            }
        }
        Ok(true)
    }
}
fn serve(listener: UnixListener, mut t: Tree, interval: Duration) -> io::Result<()> {
    let mut clients = Vec::<Client>::new();
    let mut used = 0;
    let mut batch = None;
    let mut due = Instant::now() + interval;
    let mounts = fs::File::open("/proc/self/mountinfo")?;
    let mut pf = Vec::with_capacity(67);
    while !stopped() {
        let now = Instant::now();
        let mut wake = batch;
        if t.blind != 0 || !t.present || t[ROOT].wd == 0 {
            if now >= due {
                if t[ROOT].wd == 0 {
                    t.enqueue(ROOT, true);
                } else {
                    for i in 1..t.nodes.len() as Id {
                        if t[i].blind {
                            t.enqueue(i, false);
                        }
                    }
                }
                t.flush();
                t.rechecks += 1;
                due = Instant::now() + interval.max(now.elapsed() * 20);
            }
            wake = Some(batch.map_or(due, |b: Instant| b.min(due)));
        }
        if batch.is_some_and(|b| now >= b) {
            t.catchup()?;
            batch = None;
            continue;
        }
        pf.clear();
        let mut add = |fd, events| {
            pf.push(Poll {
                fd,
                events,
                revents: 0,
            })
        };
        add(listener.as_raw_fd(), 1);
        add(
            if batch.is_none() {
                t.fd.as_raw_fd()
            } else {
                -1
            },
            1,
        );
        add(mounts.as_raw_fd(), 2);
        for c in &clients {
            add(
                c.stream.as_raw_fd(),
                if c.output.is_empty() { 1 } else { 4 },
            );
        }
        let ms = wake.map_or(-1, |w| {
            (w.saturating_duration_since(Instant::now()).as_millis() + 1).min(i32::MAX as u128)
                as i32
        });
        let ms = if t.link_work { 0 } else { ms };
        if unsafe { poll(pf.as_mut_ptr(), pf.len(), ms) } < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(e);
        }
        if stopped() {
            break;
        }
        if pf[2].revents != 0 {
            t.sweep()?;
            continue;
        }
        if t.link_work {
            t.catchup()?;
        }
        if pf[1].revents != 0 {
            batch = Some(Instant::now() + Duration::from_millis(50));
        }
        for k in (0..clients.len()).rev() {
            let flags = pf[3 + k].revents;
            if flags == 0 {
                continue;
            }
            if flags & 56 != 0 || !clients[k].serve(flags, &mut t, &mut used).unwrap_or(false) {
                used -= clients.swap_remove(k).output.len();
            }
        }
        if pf[0].revents != 0 {
            let (stream, _) = listener.accept()?;
            if clients.len() < 64 {
                stream.set_nonblocking(true)?;
                clients.push(Client {
                    stream,
                    input: vec![],
                    output: String::new(),
                    pos: 0,
                });
            }
        }
    }
    Ok(())
}
fn main() -> io::Result<()> {
    let mut args = env::args_os().skip(1);
    let mut dir = None;
    let mut question = None;
    let mut status = false;
    let mut sock = OsString::new();
    let mut limit = fs::read_to_string("/proc/sys/fs/inotify/max_user_watches")
        .ok()
        .and_then(|s| s.trim().parse::<usize>().ok())
        .unwrap_or(8192)
        / 2;
    let mut interval = 30.;
    while let Some(a) = args.next() {
        match a.as_bytes() {
            b"--socket" => sock = args.next().ok_or(io::ErrorKind::InvalidInput)?,
            b"--ask" => question = Some(args.next().ok_or(io::ErrorKind::InvalidInput)?),
            b"--status" => status = true,
            b"--max-watches" => {
                limit = args
                    .next()
                    .and_then(|s| s.to_str()?.parse().ok())
                    .ok_or(io::ErrorKind::InvalidInput)?
            }
            b"--recheck" => {
                interval = args
                    .next()
                    .and_then(|s| s.to_str()?.parse::<f64>().ok())
                    .filter(|&x| x > 0. && x < 1e10)
                    .ok_or(io::ErrorKind::InvalidInput)?
            }
            _ => dir = Some(a),
        }
    }
    if status || question.is_some() {
        let mut s = UnixStream::connect(sock)?;
        let mut req = String::new();
        if let Some(path) = question {
            req.push_str(r#"{"ask":"total","path":"#);
            quote(&mut req, path.as_bytes());
            req.push('}');
        } else {
            req.push_str(r#"{"ask":"status"}"#);
        }
        writeln!(s, "{req}")?;
        use std::io::BufRead;
        let mut line = String::new();
        io::BufReader::new(s)
            .take((MAX + 1) as u64)
            .read_line(&mut line)?;
        print!("{line}");
        return Ok(());
    }
    let root = fs::canonicalize(dir.ok_or(io::ErrorKind::InvalidInput)?)?;
    unsafe {
        signal(15, stop);
        signal(2, stop);
        umask(0o177);
    }
    if fs::symlink_metadata(&sock)
        .is_ok_and(|m| m.file_type().is_socket() && m.uid() == unsafe { getuid() })
    {
        match UnixStream::connect(&sock) {
            Err(e) if e.kind() == io::ErrorKind::ConnectionRefused => fs::remove_file(&sock)?,
            _ => {
                eprintln!("already running");
                std::process::exit(1);
            }
        }
    }
    let listener = UnixListener::bind(&sock)?;
    LISTENER.store(listener.as_raw_fd(), Ordering::Relaxed);
    let owner = fs::symlink_metadata(&sock)?;
    let result = Tree::new(root, limit)
        .and_then(|tree| serve(listener, tree, Duration::from_secs_f64(interval)));
    if fs::symlink_metadata(&sock).is_ok_and(|m| m.ino() == owner.ino() && m.dev() == owner.dev()) {
        fs::remove_file(&sock)?;
    }
    result
}
