//! A prototype queue that gives cooperating local processes one SQLite writer, and scoped reads, over a Unix socket.
//! One thread runs every request, so reads and writes take turns.
//! One mutex guards every decision about permission. No SQL, file or socket work happens while it is held.
use crate::{
    commit, db::Db, locate, papers, valid_request, Act, Error, Outcome, Page, Query, Session, MAX_INPUT,
    SUFFIXES,
};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    ffi::{c_int, c_void},
    fs::{self, File},
    io::{self, ErrorKind, Read, Write},
    os::{
        fd::AsRawFd,
        unix::{
            fs::{DirBuilderExt, FileTypeExt, MetadataExt},
            net::{UnixListener, UnixStream},
        },
    },
    path::{Path, PathBuf},
    sync::{Arc, Condvar, Mutex, MutexGuard},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

#[cfg(test)]
mod tests;

const VERSION: &str = "rkb-queue/1";
/// Reads have a protocol of their own, so the one for writes stays as it was.
const READ_VERSION: &str = "rkb-read/1";
const SOCKET: &str = "queue.sock";
const MAX_PROJECTS: usize = 8;
/// Connections whose request is not admitted yet.
const MAX_ARRIVING: usize = 16;
/// Admitted requests of one project. Each holds at most one record or one result, so this also bounds the memory.
const MAX_ADMITTED: usize = 8;
/// The longest line in either direction, in bytes.
const MAX_LINE: usize = 1024;
/// The longest query, in bytes.
const MAX_QUERY: usize = 4096;
/// The longest result of a query, in bytes. Any record that a write accepts fits.
const MAX_RESULT: usize = 2 * MAX_INPUT;
/// The rows in it, each with a separator. Three bytes are for what surrounds them.
const MAX_ROWS: usize = MAX_RESULT - 3;
/// How often an idle thread looks again.
const TICK: Duration = Duration::from_millis(20);
/// For a whole reply, however slowly the client takes it.
const SEND: Duration = Duration::from_secs(1);

const HELD: &str = "project is held";
const STOPPING: &str = "service is stopping";
const HALTED: &str = "service halted";
const LATE: &str = "out of time";
const BUSY: &str = "busy";
const CANCELLED: &str = "cancelled";
const UNSAFE: &str = "store is not safe to open";
const RETRY: &str = "retry with the same request id and record";
/// The status of a result. Its detail follows the line instead of being in it.
const ROWS: &str = "rows";

/// Header and record are each timed on their own. The total runs from the connection to the decision to commit.
#[derive(Clone, Copy)]
struct Limits {
    header: Duration,
    record: Duration,
    total: Duration,
    /// How often a waiting request looks for a closed connection, a lost permission or its deadline.
    poll: Duration,
}
const LIMITS: Limits = Limits {
    header: Duration::from_secs(2),
    record: Duration::from_secs(2),
    total: Duration::from_secs(10),
    poll: TICK,
};

#[derive(Clone, Copy, PartialEq)]
enum Step {
    /// Bytes have arrived, and their deadline is about to be checked again.
    Received,
    /// All but COMMIT is done, and permission is about to be checked.
    Prepared,
    /// Permission was given, and COMMIT is next.
    Committing,
    /// The connection to the store has ended, and nobody knows the outcome yet.
    Finished,
    /// The reply is decided but not sent.
    Sending,
}
/// Lets tests pause at a step or make COMMIT fail.
trait Steps: Send + Sync {
    fn at(&self, _: Step) {}
    fn commit(&self, db: &Db) -> crate::Result<()> {
        commit(db)
    }
}
struct Normal;
impl Steps for Normal {}

/// What ends a request: a status and a detail.
#[derive(Debug)]
struct Reply(&'static str, String);
/// A rule forbids this request.
fn refused(why: &str) -> Reply {
    Reply("refused", why.into())
}
/// This call stored nothing. The same request may work later, and an earlier one may already be stored.
fn not_run(why: &str) -> Reply {
    Reply("not_run", why.into())
}
fn unknown(why: &str) -> Reply {
    Reply("unknown", why.into())
}

/// The core refused or failed a request, which stored nothing.
fn failed(e: Error) -> Reply {
    match e.code {
        None => refused(&e.text),
        Some(5) => not_run("store is busy"),
        Some(_) => not_run("store error"),
    }
}
/// Whether an error says something bad about the disk. A failed statement (1), a busy store (5) and a broken
/// constraint (19) do not.
fn doubtful(e: &Error) -> bool {
    e.code.is_some_and(|c| ![1, 5, 19].contains(&c))
}

/// How an admitted request ended.
enum End {
    NotRun(&'static str),
    Ran(Outcome),
    Read(crate::Result<String>),
}
impl End {
    /// Called with the state locked, this is the point where a receipt is released. A later hold does not take it back.
    /// Without permission, nothing may tell that a write is stored, or suggest that a stored one is not.
    /// What a query found is released only if the query could still start now.
    fn reply(self, open: bool, allowed: Result<(), &'static str>) -> Reply {
        let (status, receipt) = match self {
            End::NotRun(why) => return not_run(why),
            End::Read(result) => {
                return match (allowed, result) {
                    (Err(why), _) => not_run(why),
                    (Ok(()), Ok(rows)) => Reply(ROWS, rows),
                    (Ok(()), Err(e)) => failed(e),
                }
            }
            End::Ran(Outcome::Rejected(_)) if !open => return not_run(HELD),
            End::Ran(_) if !open => return unknown(HELD),
            End::Ran(Outcome::Committed(receipt)) => ("committed", receipt),
            End::Ran(Outcome::Replayed(receipt)) => ("replayed", receipt),
            End::Ran(Outcome::Rejected(e)) => return failed(e),
            End::Ran(Outcome::Unknown(_)) => {
                return unknown(RETRY)
            }
        };
        if status.len() + receipt.json.len() + 2 > MAX_LINE {
            return unknown("receipt is too long to send");
        }
        Reply(status, receipt.json)
    }
}

enum Work {
    Write { act: Act, request: String, record: String },
    /// With `write`, this also needs a store that can be written.
    Read { query: String, write: bool },
}
struct Job {
    id: u64,
    work: Work,
    /// To look for a closed connection just before the decision to commit.
    stream: Arc<UnixStream>,
}
struct Project {
    slug: String,
    writable: bool,
    open: bool,
    waiting: VecDeque<Job>,
}
/// An admitted request. It stays listed until its reply is sent and its connection closed.
struct Request {
    project: usize,
    deadline: Instant,
    cancelled: bool,
    end: Option<End>,
}
struct State {
    projects: Vec<Project>,
    requests: HashMap<u64, Request>,
    last_id: u64,
    /// The project whose turn is next.
    turn: usize,
    arriving: usize,
    stopping: bool,
    halted: bool,
    /// The writer thread panicked, so nobody will end the request it was running.
    failed: bool,
}
impl State {
    fn project(&self, slug: &str) -> Option<usize> {
        self.projects.iter().position(|p| p.slug == slug)
    }
    fn admitted(&self, project: usize) -> usize {
        self.requests.values().filter(|r| r.project == project).count()
    }
    /// Whether any connection is left.
    fn busy(&self) -> bool {
        self.arriving > 0 || !self.requests.is_empty()
    }
    fn available(&self, project: usize) -> Result<(), &'static str> {
        if self.halted {
            Err(HALTED)
        } else if self.stopping {
            Err(STOPPING)
        } else if !self.projects[project].open {
            Err(HELD)
        } else {
            Ok(())
        }
    }
    /// Whether a request may still go ahead. This is the only such decision, up to and including the one to commit.
    fn check(&self, id: u64) -> Result<(), &'static str> {
        let request = &self.requests[&id];
        self.available(request.project)?;
        if request.cancelled {
            Err(CANCELLED)
        } else if Instant::now() >= request.deadline {
            Err(LATE)
        } else {
            Ok(())
        }
    }
    /// Records a closed connection. Nothing takes this back.
    fn cancel(&mut self, id: u64, gone: bool) {
        if let Some(request) = self.requests.get_mut(&id) {
            request.cancelled |= gone;
        }
    }
    fn finish(&mut self, id: u64, end: End) {
        if let Some(request) = self.requests.get_mut(&id) {
            request.end = Some(end);
        }
    }
    /// Ends a request that may not go ahead, if it is still waiting. The writer decides for a running one.
    fn sweep(&mut self, id: u64) {
        if let Err(why) = self.check(id) {
            let waiting = &mut self.projects[self.requests[&id].project].waiting;
            if let Some(i) = waiting.iter().position(|job| job.id == id) {
                waiting.remove(i);
                self.finish(id, End::NotRun(why));
            }
        }
    }
    /// Takes the oldest request of the next project that has one.
    fn next(&mut self) -> Option<(String, Job)> {
        let count = self.projects.len();
        for project in (self.turn..self.turn + count).map(|i| i % count) {
            while let Some(job) = self.projects[project].waiting.pop_front() {
                match self.check(job.id) {
                    Ok(()) => {
                        self.turn = project + 1;
                        return Some((self.projects[project].slug.clone(), job));
                    }
                    Err(why) => self.finish(job.id, End::NotRun(why)),
                }
            }
        }
        None
    }
}

struct Shared {
    state: Mutex<State>,
    changed: Condvar,
    store: PathBuf,
    /// The device and inode of the locked store directory.
    locked: (u64, u64),
    /// The inboxes outside the store, by project.
    inboxes: HashMap<String, PathBuf>,
    peer: u32,
    limits: Limits,
    steps: Box<dyn Steps>,
}
impl Shared {
    fn lock(&self) -> MutexGuard<'_, State> {
        // A panic elsewhere must not stop the shutdown, but nothing more may be written.
        self.state.lock().unwrap_or_else(|poisoned| {
            let mut state = poisoned.into_inner();
            state.halted = true;
            state
        })
    }
    /// The writer thread. It ends when the service is stopping and no connection is left.
    fn work(&self) {
        let _ending = Ending(self);
        let mut state = self.lock();
        loop {
            if let Some((slug, job)) = state.next() {
                drop(state);
                let id = job.id;
                let (end, doubt) = self.perform(&slug, job);
                self.steps.at(Step::Finished);
                state = self.lock();
                state.halted |= doubt;
                state.finish(id, end);
                self.changed.notify_all();
            } else if state.stopping && !state.busy() {
                return;
            } else {
                state = self.changed.wait(state).unwrap();
            }
        }
    }
    /// Runs one request. Also tells whether the store is now in doubt, so that no other may run. The job ends here,
    /// so that only its own thread still holds the connection when the end is known.
    fn perform(&self, slug: &str, job: Job) -> (End, bool) {
        // Sessions open the store by its path, so its identity is checked before, just before COMMIT, and after.
        let check = || check_store(&self.store, self.locked);
        let write = !matches!(job.work, Work::Read { write: false, .. });
        let session = check().and_then(|_| Session::open(&self.store, Some(slug), write));
        let session = match session {
            Ok(session) => session.receiving(self.inboxes.get(slug).cloned()),
            Err(e) if e.code == Some(5) => return (End::NotRun("store is busy"), false),
            Err(_) => return (End::NotRun(UNSAFE), true),
        };
        let (act, request, record) = match &job.work {
            Work::Write { act, request, record } => (*act, request, record),
            Work::Read { query, .. } => {
                let rows = parse_query(query).and_then(|q| session.read_within(q, MAX_ROWS));
                if check().is_err() {
                    return (End::NotRun(UNSAFE), true);
                }
                let doubt = rows.as_ref().is_err_and(doubtful);
                return (End::Read(rows.map(|rows| format!("[{}]\n", rows.join(",")))), doubt);
            }
        };
        let mut stopped = None;
        let allow = || -> crate::Result<()> {
            self.steps.at(Step::Prepared);
            let (gone, safe) = (gone(&job.stream), check().is_ok());
            let mut state = self.lock();
            state.cancel(job.id, gone);
            let decision = if safe { state.check(job.id) } else { Err(UNSAFE) };
            drop(state);
            decision.map_err(|why| {
                stopped = Some(why);
                why.into()
            })
        };
        let outcome = session.acting(act).write_if(request, record, allow, |db| {
            self.steps.at(Step::Committing);
            self.steps.commit(db)
        });
        if let (Outcome::Rejected(_), Some(why)) = (&outcome, stopped) {
            return (End::NotRun(why), why == UNSAFE);
        }
        let outcome = check().map_or_else(Outcome::Unknown, |_| outcome);
        let doubt = match &outcome {
            Outcome::Unknown(_) => true,
            Outcome::Rejected(e) => doubtful(e),
            _ => false,
        };
        (End::Ran(outcome), doubt)
    }
}

/// Tells everyone if the writer thread panics.
struct Ending<'a>(&'a Shared);
impl Drop for Ending<'_> {
    fn drop(&mut self) {
        if thread::panicking() {
            let mut state = self.0.lock();
            (state.halted, state.failed) = (true, true);
            self.0.changed.notify_all();
        }
    }
}

/// A connection's share of the limits, given back when dropped.
struct Place {
    shared: Arc<Shared>,
    since: Instant,
    /// The request, once admitted.
    id: Option<u64>,
}
impl Place {
    fn take(shared: &Arc<Shared>) -> Result<Self, Reply> {
        let mut state = shared.lock();
        if state.stopping {
            return Err(not_run(STOPPING));
        }
        if state.arriving >= MAX_ARRIVING {
            return Err(not_run(BUSY));
        }
        state.arriving += 1;
        Ok(Place {
            shared: shared.clone(),
            since: Instant::now(),
            id: None,
        })
    }
    fn admit(&mut self, slug: &str, write: bool) -> Result<(), Reply> {
        let mut state = self.shared.lock();
        let project = state.project(slug).filter(|p| state.projects[*p].writable || !write);
        let Some(project) = project else {
            return Err(refused(if write { "project is not writable" } else { "project is not readable" }));
        };
        state.available(project).map_err(not_run)?;
        if state.admitted(project) >= MAX_ADMITTED {
            return Err(not_run(BUSY));
        }
        state.arriving -= 1;
        state.last_id += 1;
        let id = state.last_id;
        let request = Request {
            project,
            deadline: self.since + self.shared.limits.total,
            cancelled: false,
            end: None,
        };
        state.requests.insert(id, request);
        self.id = Some(id);
        Ok(())
    }
    /// Queues an admitted request, waits for its end, and decides the reply.
    fn run(&self, id: u64, work: Work, stream: &Arc<UnixStream>) -> Reply {
        let mut state = self.shared.lock();
        if let Err(why) = state.check(id) {
            return not_run(why);
        }
        let project = state.requests[&id].project;
        let job = Job { id, work, stream: stream.clone() };
        state.projects[project].waiting.push_back(job);
        self.shared.changed.notify_all();
        loop {
            let end = state.requests.get_mut(&id).and_then(|r| r.end.take());
            if let Some(end) = end {
                return end.reply(state.projects[project].open, state.check(id));
            }
            // A waiting request has been swept by now, so this one was running.
            if state.failed {
                return unknown(RETRY);
            }
            state = self.shared.changed.wait_timeout(state, self.shared.limits.poll).unwrap().0;
            drop(state);
            let gone = gone(stream);
            state = self.shared.lock();
            state.cancel(id, gone);
            state.sweep(id);
        }
    }
}
impl Drop for Place {
    fn drop(&mut self) {
        let mut state = self.shared.lock();
        match self.id {
            Some(id) => drop(state.requests.remove(&id)),
            None => state.arriving -= 1,
        }
        self.shared.changed.notify_all();
    }
}

extern "C" {
    fn getsockopt(fd: c_int, level: c_int, name: c_int, value: *mut c_void, len: *mut u32)
        -> c_int;
    fn recv(fd: c_int, buffer: *mut c_void, len: usize, flags: c_int) -> isize;
    fn geteuid() -> u32;
}
pub(crate) fn me() -> u32 {
    // SAFETY: this call has no arguments and cannot fail.
    unsafe { geteuid() }
}
/// The user that opened the connection, according to the kernel.
fn peer(stream: &UnixStream) -> Option<u32> {
    let mut who = [u32::MAX; 3]; // struct ucred: process, user, group
    let size = std::mem::size_of_val(&who) as u32;
    let mut len = size;
    // SAFETY: the descriptor is open, and the kernel writes at most len bytes to the array. The numbers are
    // SOL_SOCKET and SO_PEERCRED on x86 and Arm Linux. Elsewhere they would fail, which denies the peer.
    let code = unsafe { getsockopt(stream.as_raw_fd(), 1, 17, who.as_mut_ptr().cast(), &mut len) };
    (code == 0 && len == size).then_some(who[1])
}

/// Checks that the path still names the locked directory, and that it and its files belong only to this user.
/// Session::open refuses links and special files.
fn check_store(store: &Path, locked: (u64, u64)) -> crate::Result<()> {
    let m = fs::symlink_metadata(store).map_err(|_| "cannot check the store")?;
    if identity(&m) != locked {
        return Err("store directory was replaced".into());
    }
    if m.uid() != me() || m.mode() & 0o077 != 0 {
        return Err("only you may own and enter the store directory".into());
    }
    for suffix in SUFFIXES {
        match fs::symlink_metadata(store.join(format!("store.db{suffix}"))) {
            Ok(m) if m.uid() == me() => {}
            Ok(_) => return Err("store file belongs to another user".into()),
            Err(e) if e.kind() == ErrorKind::NotFound && !suffix.is_empty() => {}
            Err(_) => return Err("cannot check the store".into()),
        }
    }
    Ok(())
}

/// The acceptor thread. Its listener does not block, so it always notices that the service is stopping.
fn accept(listener: &UnixListener, shared: &Arc<Shared>) {
    while !shared.lock().stopping {
        match listener.accept() {
            Err(_) => thread::sleep(TICK),
            Ok((stream, _)) => match Place::take(shared) {
                // If no thread can start, this closes the connection before any "go".
                Ok(place) => drop(thread::Builder::new().spawn(move || serve(stream, place))),
                Err(reply) => {
                    if stream.set_nonblocking(true).is_ok() {
                        send(&stream, &reply);
                    }
                }
            },
        }
    }
}

fn serve(stream: UnixStream, mut place: Place) {
    let stream = Arc::new(stream);
    let (Ok(reply) | Err(reply)) = exchange(&stream, &mut place);
    place.shared.steps.at(Step::Sending);
    send(&stream, &reply);
    // The request counts as outstanding until its connection is closed.
    drop(stream);
    drop(place);
}
fn exchange(stream: &Arc<UnixStream>, place: &mut Place) -> Result<Reply, Reply> {
    let failed = |_| not_run("connection failed");
    stream.set_write_timeout(Some(SEND)).map_err(failed)?;
    if peer(stream) != Some(place.shared.peer) {
        return Err(refused("peer is not allowed"));
    }
    let limits = place.shared.limits;
    let line = read_header(place, stream, place.since + limits.header)?;
    let Header { slug, write, request, length } = parse(&line)?;
    place.admit(slug, write)?;
    let Some(id) = place.id else {
        return Err(not_run(BUSY));
    };
    let mut output: &UnixStream = stream;
    output.write_all(b"go\n").map_err(failed)?;
    let until = (Instant::now() + limits.record).min(place.since + limits.total);
    let mut record = vec![0; length];
    let mut got = 0;
    while got < length {
        got += read(place, stream, &mut record[got..], until)?;
    }
    let record = String::from_utf8(record).map_err(|_| refused("record must be UTF-8"))?;
    // From here on, only send() decides how long a reply may take.
    stream.set_nonblocking(true).map_err(failed)?;
    if gone(stream) {
        return Err(not_run(CANCELLED));
    }
    let work = match request {
        Some((act, request)) => Work::Write { act, request: request.into(), record },
        None => Work::Read { query: record, write },
    };
    Ok(place.run(id, work, stream))
}
fn send(mut stream: &UnixStream, Reply(status, detail): &Reply) {
    let (line, rest) = match *status {
        ROWS => (format!("{ROWS}\t{}\n", detail.len()), detail.as_str()),
        _ => (format!("{status}\t{detail}\n"), ""),
    };
    let until = Instant::now() + SEND;
    for mut part in [line.as_bytes(), rest.as_bytes()] {
        while !part.is_empty() {
            // Nothing can be done about a lost reply. The client must treat it as unknown.
            if Instant::now() >= until {
                return;
            }
            match stream.write(part) {
                Ok(n) => part = &part[n..],
                Err(e) => match e.kind() {
                    ErrorKind::WouldBlock | ErrorKind::TimedOut => thread::sleep(Duration::from_millis(1)),
                    ErrorKind::Interrupted => {}
                    _ => return,
                },
            }
        }
    }
}
/// Reads what has arrived, waiting until one fixed moment, however slowly the client sends.
fn read(
    place: &Place,
    mut stream: &UnixStream,
    buffer: &mut [u8],
    until: Instant,
) -> Result<usize, Reply> {
    loop {
        let left = until.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(not_run(LATE));
        }
        let read = stream.set_read_timeout(Some(left)).and_then(|_| stream.read(buffer));
        place.shared.steps.at(Step::Received);
        match read {
            // Even the last byte must be in time.
            Ok(_) if Instant::now() >= until => return Err(not_run(LATE)),
            Ok(0) => return Err(refused("incomplete request")),
            Ok(n) => return Ok(n),
            Err(e) => match e.kind() {
                ErrorKind::WouldBlock | ErrorKind::TimedOut | ErrorKind::Interrupted => {}
                _ => return Err(refused("incomplete request")),
            },
        }
    }
}
fn read_header(place: &Place, stream: &UnixStream, until: Instant) -> Result<String, Reply> {
    let mut line = [0; MAX_LINE];
    let mut got = 0;
    while got < MAX_LINE {
        got += read(place, stream, &mut line[got..], until)?;
        if let Some(end) = line[..got].iter().position(|b| *b == b'\n') {
            // Nothing may follow before "go".
            if end + 1 < got {
                break;
            }
            let line = std::str::from_utf8(&line[..end]);
            return line.map(String::from).map_err(|_| refused("invalid request"));
        }
    }
    Err(refused("invalid request"))
}
/// What the first line asks for.
struct Header<'a> {
    slug: &'a str,
    /// Whether the project must be writable.
    write: bool,
    /// What a write is for, and its request ID. A query has none.
    request: Option<(Act, &'a str)>,
    /// The size of the record or query that follows.
    length: usize,
}
fn parse(line: &str) -> Result<Header<'_>, Reply> {
    let size = |text: &str, most: usize, why: &str| {
        let length = text.parse::<usize>().ok().filter(|n| (1..=most).contains(n));
        length.ok_or_else(|| refused(why))
    };
    let fields: Vec<&str> = line.split('\t').collect();
    match fields[..] {
        [VERSION, act @ ("write" | "cite" | "attach"), slug, request, length] => {
            let act = match act {
                "cite" => Act::Cite,
                "attach" => Act::Attach,
                _ => Act::Write,
            };
            valid_request(request, true).map_err(|e| refused(&e.text))?;
            let length = size(length, MAX_INPUT, "record length is out of range")?;
            Ok(Header { slug, write: true, request: Some((act, request)), length })
        }
        [VERSION, _, _, _, _] => Err(refused("only write is served")),
        [READ_VERSION, access @ ("read" | "write"), slug, length] => {
            let length = size(length, MAX_QUERY, "query length is out of range")?;
            Ok(Header { slug, write: access == "write", request: None, length })
        }
        [VERSION | READ_VERSION, ..] => Err(refused("invalid request")),
        _ => Err(refused("unsupported protocol version")),
    }
}
/// A query is the arguments of the same `rkb` command, all of them given, with a NUL between them.
fn parse_query(text: &str) -> crate::Result<Query<'_>> {
    let number = |text: &str| text.parse::<usize>().map_err(|_| Error::from("invalid integer"));
    let page = |limit: &str, offset: &str| -> crate::Result<Page> {
        Ok(Page { limit: number(limit)?, offset: number(offset)? })
    };
    let args: Vec<&str> = text.split('\0').collect();
    Ok(match args[..] {
        ["projects"] => Query::Projects,
        ["search", project, phrase, kind, limit, offset] => Query::Search {
            project,
            phrase,
            kind: Some(kind).filter(|k| *k != "-"),
            page: page(limit, offset)?,
        },
        ["list", project, kind, limit, offset] => Query::List {
            project,
            kind: Some(kind).filter(|k| *k != "-"),
            page: page(limit, offset)?,
        },
        ["show", uid] => Query::Show { uid, revision: None },
        ["links", uid, limit, offset] => Query::Links { uid, page: page(limit, offset)? },
        // The last argument came later, so it may be missing.
        ["bib", project, find, limit, offset, ref pdfs @ ..] if pdfs.len() < 2 => Query::Bib {
            project,
            find: Some(find).filter(|f| *f != "-"),
            page: page(limit, offset)?,
            pdfs: pdfs.first().map_or(Ok(0), |x| number(x))?,
        },
        ["entries", project, find, limit, offset] => Query::Entries {
            project,
            find: Some(find).filter(|f| *f != "-"),
            page: page(limit, offset)?,
        },
        ["inbox", offset] => Query::Inbox { offset: number(offset)? },
        ["folder"] => Query::Folder,
        ["pdf", uid, offset] => Query::Pdf { uid, offset: number(offset)? },
        _ => return Err("invalid query".into()),
    })
}
/// Whether the client closed its side, or broke the protocol by sending more. It takes nothing from the stream, so two
/// threads may ask.
fn gone(stream: &UnixStream) -> bool {
    let mut byte = 0u8;
    // SAFETY: the descriptor is open, and at most one byte is written. The flags are MSG_PEEK and MSG_DONTWAIT.
    let got = unsafe { recv(stream.as_raw_fd(), (&mut byte as *mut u8).cast(), 1, 0x42) };
    let waiting = [ErrorKind::WouldBlock, ErrorKind::Interrupted];
    got >= 0 || !waiting.contains(&io::Error::last_os_error().kind())
}

fn identity(m: &fs::Metadata) -> (u64, u64) {
    (m.dev(), m.ino())
}

/// The private directory made for the socket, and the socket in it once bound.
struct Socket {
    dir: PathBuf,
    dir_identity: (u64, u64),
    /// The open listener keeps both inodes in use, so nothing that replaces them can have the same identity.
    bound: Option<(Arc<UnixListener>, (u64, u64))>,
}
impl Socket {
    fn create(dir: &Path) -> crate::Result<Self> {
        let (true, Some(parent), Some(name)) = (dir.is_absolute(), dir.parent(), dir.file_name())
        else {
            return Err("socket directory must be an absolute path".into());
        };
        let parent = parent.canonicalize().map_err(|_| "socket directory needs an existing parent")?;
        let m = fs::metadata(&parent).map_err(|_| "cannot check the socket directory's parent")?;
        if m.uid() != me() || m.mode() & 0o022 != 0 {
            return Err("only you may own and write to the socket directory's parent".into());
        }
        let dir = parent.join(name);
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&dir)
            .map_err(|_| "socket directory exists or cannot be created")?;
        let m = fs::symlink_metadata(&dir).map_err(|_| "cannot check the socket directory")?;
        Ok(Socket {
            dir,
            dir_identity: identity(&m),
            bound: None,
        })
    }
    fn bind(&mut self) -> io::Result<Arc<UnixListener>> {
        let path = self.dir.join(SOCKET);
        let listener = Arc::new(UnixListener::bind(&path)?);
        listener.set_nonblocking(true)?;
        let m = fs::symlink_metadata(path)?;
        self.bound = Some((listener.clone(), identity(&m)));
        Ok(listener)
    }
    /// Removes only what this service made, and tells whether nothing is left. In doubt, everything stays.
    fn remove(self) -> bool {
        let found = |path: &Path| fs::symlink_metadata(path).ok();
        if !found(&self.dir).is_some_and(|m| m.is_dir() && identity(&m) == self.dir_identity) {
            return false;
        }
        if let Some((_listener, made)) = &self.bound {
            let path = self.dir.join(SOCKET);
            let ours = |m: fs::Metadata| m.file_type().is_socket() && identity(&m) == *made;
            if !found(&path).is_some_and(ours) || fs::remove_file(&path).is_err() {
                return false;
            }
        }
        // This fails if anything else is in it.
        fs::remove_dir(&self.dir).is_ok()
    }
}

/// What the person who starts the service allows. Everything else is refused.
pub struct Policy<'a> {
    pub store: &'a Path,
    /// A directory to create for the socket, named "queue.sock".
    pub socket_dir: &'a Path,
    /// The only user whose processes may connect. It must be the one running the service.
    pub peer: u32,
    /// The existing projects that can be opened for reading and writing.
    pub projects: &'a [String],
}

/// A running queue. Every project starts held. Dropping it stops it, but only stop() tells how that went.
pub struct Service {
    shared: Arc<Shared>,
    /// The acceptor, then the writer.
    threads: Vec<JoinHandle<()>>,
    /// Taken when the service shuts down.
    socket: Option<Socket>,
    // Released after everything above has ended.
    _lock: File,
}
impl Service {
    pub fn start(policy: &Policy) -> crate::Result<Self> {
        Self::start_with(policy, &[], &[])
    }
    /// The same, with other existing projects that can be opened for reading only, and with directories outside the store
    /// that hold the PDFs for some of the projects that can be written.
    pub fn start_with(policy: &Policy, read_only: &[String], inboxes: &[(String, PathBuf)]) -> crate::Result<Self> {
        if policy.peer != me() {
            return Err("the allowed peer must be the user running the service".into());
        }
        Self::launch_with(policy, (read_only, inboxes), LIMITS, Box::new(Normal))
    }
    #[cfg(test)]
    fn launch(policy: &Policy, limits: Limits, steps: Box<dyn Steps>) -> crate::Result<Self> {
        Self::launch_with(policy, (&[], &[]), limits, steps)
    }
    fn launch_with(
        policy: &Policy,
        (read_only, inboxes): (&[String], &[(String, PathBuf)]),
        limits: Limits,
        steps: Box<dyn Steps>,
    ) -> crate::Result<Self> {
        let writable = policy.projects.iter().map(|slug| (slug, true));
        let grants: Vec<_> = writable.chain(read_only.iter().map(|slug| (slug, false))).collect();
        let count = grants.len();
        let unique = grants.iter().map(|(slug, _)| slug).collect::<HashSet<_>>().len() == count;
        if !(1..=MAX_PROJECTS).contains(&count) || !unique {
            return Err("name 1 to 8 different projects".into());
        }
        let file = locate(policy.store)?;
        let store = file.parent().ok_or("cannot open store")?;
        let lock = File::open(store).map_err(|_| "cannot open store")?;
        let m = lock.metadata().map_err(|_| "cannot open store")?;
        let locked = identity(&m);
        // Locking the directory itself adds no file to the store. The lock ends with this process.
        lock.try_lock().map_err(|_| "store is in use by another queue service")?;
        check_store(store, locked)?;
        for (slug, folder) in inboxes {
            if !policy.projects.contains(slug) || inboxes.iter().filter(|(other, _)| other == slug).count() > 1 {
                return Err("name one inbox at most, and only for a project that may be written".into());
            }
            let plain = folder.to_str().is_some_and(|f| !f.contains(char::is_control));
            let real = folder.canonicalize().is_ok_and(|f| f == *folder && !f.starts_with(store));
            if !plain || !real || !papers::is_own_folder(folder) {
                return Err("an inbox must be a real directory outside the store that only you may write to".into());
            }
        }
        for (slug, writable) in &grants {
            Session::open(store, Some(slug), *writable)?.read_within(Query::Projects, MAX_ROWS)?;
        }
        let project = |&(slug, writable): &(&String, bool)| Project {
            slug: slug.clone(),
            writable,
            open: false,
            waiting: VecDeque::new(),
        };
        let shared = Arc::new(Shared {
            state: Mutex::new(State {
                projects: grants.iter().map(project).collect(),
                requests: HashMap::new(),
                last_id: 0,
                turn: 0,
                arriving: 0,
                stopping: false,
                halted: false,
                failed: false,
            }),
            changed: Condvar::new(),
            store: store.into(),
            locked,
            inboxes: inboxes.iter().cloned().collect(),
            peer: policy.peer,
            limits,
            steps,
        });
        let socket = Socket::create(policy.socket_dir)?;
        // From here on, dropping the service undoes a start that fails.
        let mut service = Service {
            shared: shared.clone(),
            threads: Vec::new(),
            socket: Some(socket),
            _lock: lock,
        };
        let listener = service.socket.as_mut().map(Socket::bind);
        let listener = listener.and_then(io::Result::ok).ok_or("cannot create socket")?;
        let for_acceptor = shared.clone();
        let work: [Box<dyn FnOnce() + Send>; 2] = [
            Box::new(move || accept(&listener, &for_acceptor)),
            Box::new(move || shared.work()),
        ];
        for work in work {
            let thread = thread::Builder::new().spawn(work);
            service.threads.push(thread.map_err(|_| "cannot start a thread")?);
        }
        Ok(service)
    }

    /// Accepts requests for a project, within what the policy allows. Work from before a hold must have ended, so it
    /// cannot regain permission.
    pub fn open(&self, slug: &str) -> crate::Result<()> {
        let mut state = self.shared.lock();
        let project = state.project(slug).ok_or("project is not in the policy")?;
        match state.available(project) {
            Err(HELD) if state.admitted(project) > 0 => Err("project is still draining".into()),
            Ok(()) | Err(HELD) => {
                state.projects[project].open = true;
                Ok(())
            }
            Err(why) => Err(why.into()),
        }
    }
    /// Withdraws permission at once, and gives the number of requests that have not ended. After 0, the service
    /// commits and sends nothing more for the project until it is opened again.
    pub fn hold(&self, slug: &str) -> crate::Result<usize> {
        let mut state = self.shared.lock();
        let project = state.project(slug).ok_or("project is not in the policy")?;
        state.projects[project].open = false;
        self.shared.changed.notify_all();
        Ok(state.admitted(project))
    }
    /// Ends every request that has no decision to commit yet. A commit that has begun is completed and its receipt
    /// still sent, unless its project is held. Then releases the store. An error means that the store needs checking
    /// or that the socket directory was not cleaned up.
    pub fn stop(mut self) -> crate::Result<()> {
        self.shut_down()
    }
    fn shut_down(&mut self) -> crate::Result<()> {
        let Some(socket) = self.socket.take() else {
            return Ok(());
        };
        self.shared.lock().stopping = true;
        self.shared.changed.notify_all();
        // The writer outlasts every connection, unless it failed.
        let mut failed = false;
        for thread in self.threads.drain(..) {
            failed |= thread.join().is_err();
        }
        while self.shared.lock().busy() {
            thread::sleep(TICK);
        }
        let cleaned = socket.remove();
        if failed {
            Err("a service thread failed, check the store".into())
        } else if self.shared.lock().halted {
            Err("service had halted, check the store".into())
        } else if !cleaned {
            Err("socket directory was not cleaned up".into())
        } else {
            Ok(())
        }
    }
}
impl Drop for Service {
    fn drop(&mut self) {
        let _ = self.shut_down();
    }
}
