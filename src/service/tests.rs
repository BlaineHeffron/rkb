//! Checks of the queue over real sockets, on disposable synthetic stores. Nothing depends on lucky timing: a script
//! pauses the service at a named step or makes COMMIT fail, and each test waits for a state before it goes on.
use super::*;
use crate::{create, Receipt};
use std::{net::Shutdown, os::unix::fs::PermissionsExt};

const PATIENCE: Duration = Duration::from_secs(20);
/// Long enough that no limit is met unless a test means to.
const SLOW: Limits = Limits {
    header: PATIENCE,
    record: PATIENCE,
    total: PATIENCE,
    poll: TICK,
};

/// Waits for a condition that another thread brings about.
fn until(what: &str, mut done: impl FnMut() -> bool) {
    let start = Instant::now();
    while !done() {
        assert!(start.elapsed() < PATIENCE, "never happened: {what}");
        thread::sleep(Duration::from_millis(2));
    }
}

#[derive(Default)]
struct Script {
    /// The step to pause at next, once, and whether a thread is paused.
    pause: Mutex<(Option<Step>, bool)>,
    resumed: Condvar,
    /// Makes the next COMMIT report this SQLite code, after really committing if the flag says so. Code 0 panics.
    fault: Mutex<Option<(bool, i32)>>,
}
impl Script {
    fn pause(&self, step: Step) {
        self.pause.lock().unwrap().0 = Some(step);
    }
    fn reached(&self) {
        until("pause", || self.pause.lock().unwrap().1);
    }
    fn go(&self) {
        *self.pause.lock().unwrap() = (None, false);
        self.resumed.notify_all();
    }
}
impl Steps for Arc<Script> {
    fn at(&self, step: Step) {
        let mut pause = self.pause.lock().unwrap();
        if pause.0 != Some(step) {
            return;
        }
        *pause = (None, true);
        while pause.1 {
            pause = self.resumed.wait(pause).unwrap();
        }
    }
    fn commit(&self, db: &Db) -> crate::Result<()> {
        let fault = self.fault.lock().unwrap().take();
        let Some((stored, code)) = fault else {
            return commit(db);
        };
        if stored {
            commit(db)?;
        }
        assert_ne!(code, 0, "injected");
        Err(Error {
            code: Some(code),
            text: "injected".into(),
        })
    }
}

struct Fixture {
    root: PathBuf,
    projects: Vec<String>,
    limits: Limits,
    script: Arc<Script>,
    service: Option<Service>,
}
impl Fixture {
    /// A new store with the projects "demo" and "other", and a running service with both open.
    fn new(name: &str, limits: Limits) -> Self {
        let root = std::env::temp_dir().join(format!("rkb-queue-{name}-{}", std::process::id()));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        let mut t = Fixture {
            root,
            projects: vec!["demo".into(), "other".into()],
            limits,
            script: Arc::default(),
            service: None,
        };
        t.create();
        t.start();
        t.open();
        t
    }
    fn create(&self) {
        create(&self.store()).unwrap();
        for slug in &self.projects {
            let seed = note("seed", &format!(r#","project":"{slug}""#));
            let session = Session::open(&self.store(), None, true).unwrap();
            assert!(matches!(session.write(slug, &seed), Outcome::Committed(_)));
        }
    }
    fn store(&self) -> PathBuf {
        self.root.join("store")
    }
    fn launch(&self, socket: &str, peer: u32) -> crate::Result<Service> {
        let policy = Policy {
            store: &self.store(),
            socket_dir: &self.root.join(socket),
            peer,
            projects: &self.projects,
        };
        Service::launch(&policy, self.limits, Box::new(self.script.clone()))
    }
    fn start(&mut self) {
        self.service = Some(self.launch("run", me()).unwrap());
    }
    fn service(&self) -> &Service {
        self.service.as_ref().unwrap()
    }
    fn open(&self) {
        for slug in &self.projects {
            self.service().open(slug).unwrap();
        }
    }
    fn stop(&mut self) -> crate::Result<()> {
        self.service.take().unwrap().stop()
    }
    fn state(&self) -> MutexGuard<'_, State> {
        self.service().shared.lock()
    }
    /// Waits until every connection has ended and given back its share.
    fn drained(&self) {
        until("drain", || {
            let state = self.state();
            state.requests.is_empty() && state.arriving == 0
        });
    }
    fn waiting(&self, project: usize, count: usize) {
        until("queue", || self.state().projects[project].waiting.len() == count);
    }
    fn connect(&self) -> Client {
        let stream = UnixStream::connect(self.root.join("run/queue.sock")).unwrap();
        stream.set_read_timeout(Some(PATIENCE)).unwrap();
        Client(stream)
    }
    /// Sends one line and gives the answer.
    fn header(&self, line: &str) -> (Client, String) {
        let mut client = self.connect();
        client.send(line.as_bytes());
        let answer = client.line();
        (client, answer)
    }
    /// Sends a request up to the end of its record.
    fn submit(&self, slug: &str, request: &str, record: &str) -> Client {
        let (mut client, answer) = self.header(&header(slug, request, record.len()));
        assert_eq!(answer, "go");
        client.send(record.as_bytes());
        client
    }
    fn ask(&self, slug: &str, request: &str, record: &str) -> String {
        self.submit(slug, request, record).line()
    }
    fn raw(&self, sql: &str) -> Vec<String> {
        let db = Db::open(&self.store().join("store.db"), true, false).unwrap();
        let rows = db.query(sql).unwrap();
        db.end().unwrap();
        rows
    }
    /// The title of every revision, in the order of commits.
    fn titles(&self) -> Vec<String> {
        self.raw("SELECT title FROM revision ORDER BY rowid")
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        // A failed test may have left the service paused.
        self.script.go();
        drop(self.service.take());
        let _ = fs::remove_dir_all(&self.root);
    }
}

struct Client(UnixStream);
impl Client {
    fn send(&mut self, bytes: &[u8]) {
        self.0.write_all(bytes).unwrap();
    }
    /// The next line, without its newline. A reply without one, or longer than allowed, fails the test.
    fn line(&mut self) -> String {
        let mut line = Vec::new();
        while line.last() != Some(&b'\n') {
            assert!(line.len() < MAX_LINE, "line is too long");
            let mut byte = [0];
            let got = self.0.read(&mut byte).expect("reply was cut short by an error");
            assert_eq!(got, 1, "connection closed after {line:?}");
            line.push(byte[0]);
        }
        line.pop();
        String::from_utf8(line).unwrap()
    }
}

fn header(slug: &str, request: &str, length: usize) -> String {
    format!("rkb-queue/1\twrite\t{slug}\t{request}\t{length}\n")
}
fn note(title: &str, more: &str) -> String {
    format!(r#"{{"kind":"note","title":"{title}","text":"Synthetic"{more}}}"#)
}
/// Splits a successful reply into its status and receipt.
fn stored(reply: &str) -> (&str, &str) {
    let (status, json) = reply.split_once('\t').unwrap();
    assert!(["committed", "replayed"].contains(&status), "{reply}");
    (status, json)
}
fn uid(json: &str) -> &str {
    json.strip_prefix(r#"{"uid":""#).unwrap().split('"').next().unwrap()
}
fn at_once(count: usize, run: impl Fn(usize) -> String + Sync) -> Vec<String> {
    let (start, run) = (std::sync::Barrier::new(count), &run);
    thread::scope(|s| {
        let one = |i| {
            let start = &start;
            s.spawn(move || {
                start.wait();
                run(i)
            })
        };
        let all: Vec<_> = (0..count).map(one).collect();
        all.into_iter().map(|t| t.join().unwrap()).collect()
    })
}

const HOLD: &str = "not_run\tproject is held";
const HIDDEN: &str = "unknown\tproject is held";

#[test]
fn concurrent_clients_keep_core_semantics() {
    let t = Fixture::new("share", SLOW);
    let same = note("same", "");
    let replies = at_once(6, |_| t.ask("demo", "same", &same));
    let results: Vec<_> = replies.iter().map(|r| stored(r)).collect();
    assert_eq!(results.iter().filter(|(status, _)| *status == "committed").count(), 1);
    let first = results[0].1;
    assert!(results.iter().all(|(_, json)| *json == first), "{results:?}");
    t.drained();

    // The core finds the same receipt under the same scoped request.
    let direct = |scope: &str| {
        Session::open(&t.store(), Some(scope), true).unwrap().write("same", &same)
    };
    let receipt = Receipt {
        uid: uid(first).into(),
        revision: 1,
        json: first.into(),
    };
    assert_eq!(direct("demo"), Outcome::Replayed(receipt));
    let reused = "refused\trequest id reused with different data";
    assert_eq!(t.ask("demo", "same", &note("changed", "")), reused);
    let elsewhere = t.ask("other", "same", &same);
    assert_eq!(stored(&elsewhere).0, "committed");
    assert_ne!(uid(stored(&elsewhere).1), uid(first));

    // One ID with different payloads: one is stored, and the others are told so.
    let replies = at_once(6, |i| t.ask("demo", "mixed", &note(&format!("mixed {i}"), "")));
    assert_eq!(replies.iter().filter(|r| r.starts_with("committed\t")).count(), 1);
    assert_eq!(replies.iter().filter(|r| *r == reused).count(), 5);
    t.drained();

    // One revision, many edits.
    let edit = note("edited", &format!(r#","uid":"{}","expected":1"#, uid(first)));
    let replies = at_once(6, |i| t.ask("demo", &format!("edit-{i}"), &edit));
    let revised = format!(r#"committed{}{{"uid":"{}","revision":2}}"#, '\t', uid(first));
    let conflict = "refused\tCONFLICT: stale revision, imported record or unknown id";
    assert_eq!(replies.iter().filter(|r| **r == revised).count(), 1, "{replies:?}");
    assert_eq!(replies.iter().filter(|r| *r == conflict).count(), 5);
    t.drained();

    // Pins need the current revision, in the same project.
    let pin = |revision: u32| {
        let pin = format!(r#"{{"rel":"context","uid":"{}","revision":{revision}}}"#, uid(first));
        note("pinned", &format!(r#","pins":[{pin}]"#))
    };
    let stale = "refused\tinvalid or stale pin";
    assert_eq!(t.ask("demo", "pin", &pin(1)), stale);
    assert_eq!(t.ask("other", "pin", &pin(2)), stale);
    assert_eq!(stored(&t.ask("demo", "pin", &pin(2))).0, "committed");
    assert_eq!(t.raw("SELECT rel||dn FROM edge"), ["context2"]);
    let own = note("own", r#","project":"demo""#);
    assert_eq!(t.ask("demo", "own", &own), "refused\tinvalid record");
    // The first request still gives its first revision.
    assert_eq!(t.ask("demo", "same", &same), format!("replayed\t{first}"));
}

#[test]
fn requests_are_checked_before_their_record() {
    let t = Fixture::new("checks", SLOW);
    let before = t.titles();
    let good = header("demo", "r", 9);
    let long = "x".repeat(MAX_LINE);
    for (line, answer) in [
        (good.replace("queue/1", "queue/2"), "refused\tunsupported protocol version"),
        ("\n".into(), "refused\tunsupported protocol version"),
        (good.replace("write", "read"), "refused\tonly write is served"),
        (good.replace("write", "sql"), "refused\tonly write is served"),
        (good.replace("\t9", ""), "refused\tinvalid request"),
        (good.replace("\t9", "\t9\tmore"), "refused\tinvalid request"),
        (good.clone() + "early", "refused\tinvalid request"),
        (long, "refused\tinvalid request"),
        (header("demo", "", 9), "refused\tinvalid request id"),
        (header("demo", "a b", 9), "refused\tinvalid request id"),
        (header("demo", &"x".repeat(129), 9), "refused\tinvalid request id"),
        (header("demo", "r", 0), "refused\trecord length is out of range"),
        (header("demo", "r", MAX_INPUT + 1), "refused\trecord length is out of range"),
        (good.replace("\t9", "\t-9"), "refused\trecord length is out of range"),
        (header("absent", "r", 9), "refused\tproject is not writable"),
        (header("", "r", 9), "refused\tproject is not writable"),
        (header("demo' OR 1", "r", 9), "refused\tproject is not writable"),
    ] {
        assert_eq!(t.header(&line).1, answer, "{line:?}");
    }
    for bytes in [&b"rkb-queue/1\twr"[..], b"\xff\n"] {
        let mut client = t.connect();
        client.send(bytes);
        client.0.shutdown(Shutdown::Write).unwrap();
        assert!(client.line().starts_with("refused\t"));
    }
    // Each header promised nine bytes: too few, not UTF-8, and not JSON.
    for (record, answer) in [
        (&b"{\"cut"[..], "refused\tincomplete request"),
        (b"\xa9 2345678", "refused\trecord must be UTF-8"),
        (b"{invalid}", "refused\tinvalid JSON"),
    ] {
        let mut client = t.header(&good).0;
        client.send(record);
        if record.len() < 9 {
            client.0.shutdown(Shutdown::Write).unwrap();
        }
        assert_eq!(client.line(), answer);
    }
    // One byte too many, sent together with a good record.
    let whole = note("long", "");
    let mut client = t.header(&header("demo", "long", whole.len())).0;
    client.send(format!("{whole}x").as_bytes());
    assert_eq!(client.line(), "not_run\tcancelled");
    t.service().hold("demo").unwrap();
    assert_eq!(t.header(&good).1, HOLD);
    t.drained();
    assert_eq!(t.titles(), before);
    // The largest record is accepted, and one bad request does not spoil the next.
    t.open();
    let wide = note("wide", "");
    let padded = format!("{wide}{}", " ".repeat(MAX_INPUT - wide.len()));
    assert_eq!(stored(&t.ask("demo", "wide", &padded)).0, "committed");
}

#[test]
fn only_the_allowed_peer_is_served() {
    let mut t = Fixture::new("peer", SLOW);
    t.stop().unwrap();
    let before = t.titles();
    // The kernel reports this process's user, which this policy does not allow. start() refuses such a policy.
    t.service = Some(t.launch("run", me() + 1).unwrap());
    t.open();
    let mut client = t.connect();
    assert_eq!(client.line(), "refused\tpeer is not allowed");
    t.drained();
    t.stop().unwrap();
    assert_eq!(t.titles(), before);
    let policy = Policy {
        store: &t.store(),
        socket_dir: &t.root.join("run"),
        peer: me() + 1,
        projects: &t.projects,
    };
    let text = Service::start(&policy).err().unwrap().text;
    assert_eq!(text, "the allowed peer must be the user running the service");
}

#[test]
fn slow_clients_meet_fixed_deadlines() {
    let short = Duration::from_millis(300);
    let mut t = Fixture::new("slow", Limits { header: short, ..SLOW });
    let before = t.titles();
    let late = "not_run\tout of time";
    // Each byte arrives in good time, but the deadline does not move.
    let mut client = t.connect();
    let start = Instant::now();
    while client.0.write_all(b"x").is_ok() {
        assert!(start.elapsed() < PATIENCE && start.elapsed() < short * 20);
        thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(client.line(), late);
    t.drained();
    t.stop().unwrap();

    t.limits = Limits { record: short, ..SLOW };
    t.start();
    t.open();
    let (mut client, answer) = t.header(&header("demo", "r", 500));
    assert_eq!(answer, "go");
    while client.0.write_all(b"x").is_ok() {
        thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(client.line(), late);
    t.drained();
    assert_eq!(t.titles(), before);
}

#[test]
fn full_queues_say_so_and_projects_take_turns() {
    let t = Fixture::new("load", SLOW);
    t.script.pause(Step::Committing);
    let mut clients = vec![t.submit("demo", "a1", &note("a1", ""))];
    t.script.reached();
    for i in 2..=MAX_ADMITTED {
        let name = format!("a{i}");
        clients.push(t.submit("demo", &name, &note(&name, "")));
        t.waiting(0, i - 1);
    }
    // One project is full. The other still gets in, and gets every second turn.
    let busy = "not_run\tbusy";
    assert_eq!(t.header(&header("demo", "a9", 9)).1, busy);
    for i in 1..=2 {
        let name = format!("b{i}");
        clients.push(t.submit("other", &name, &note(&name, "")));
        t.waiting(1, i);
    }
    t.script.go();
    for client in &mut clients {
        assert_eq!(stored(&client.line()).0, "committed");
    }
    t.drained();
    let order = ["seed", "seed", "a1", "b1", "a2", "b2", "a3", "a4", "a5", "a6", "a7", "a8"];
    assert_eq!(t.titles(), order);

    // Connections that say nothing fill only their own limit, and give it back.
    let idle: Vec<_> = (0..MAX_ARRIVING).map(|_| t.connect()).collect();
    until("arrivals", || t.state().arriving == MAX_ARRIVING);
    assert_eq!(t.connect().line(), busy);
    drop(idle);
    t.drained();
    // The refused request was not kept or tried again.
    assert_eq!(t.titles(), order);
    assert_eq!(stored(&t.ask("demo", "a9", &note("a9", ""))).0, "committed");
}

#[test]
fn a_hold_stops_work_and_hides_results() {
    let t = Fixture::new("hold", SLOW);
    let old = note("old", "");
    let first = t.ask("demo", "old", &old);
    let first = stored(&first).1;
    t.drained();
    for (i, (step, request, expected, is_stored)) in [
        (Step::Prepared, "p", HOLD, false),
        (Step::Committing, "c", HIDDEN, true),
        (Step::Finished, "f", HIDDEN, true),
        (Step::Finished, "old", HIDDEN, true),
    ]
    .into_iter()
    .enumerate()
    {
        let before = t.titles().len();
        t.script.pause(step);
        let mut running = t.submit("demo", request, &old);
        t.script.reached();
        let mut queued = t.submit("demo", &format!("queued-{i}"), &old);
        t.waiting(0, 1);
        assert_eq!(t.service().hold("demo").unwrap(), 2);
        // The waiting request ends while the writer is still paused. The running one is still counted.
        assert_eq!(queued.line(), HOLD);
        until("one left", || t.service().hold("demo").unwrap() == 1);
        let draining = t.service().open("demo").unwrap_err().text;
        assert_eq!(draining, "project is still draining");
        t.script.go();
        assert_eq!(running.line(), expected);
        until("drain", || t.service().hold("demo").unwrap() == 0);
        let added = usize::from(is_stored && request != "old");
        assert_eq!(t.titles().len(), before + added);
        assert_eq!(stored(&t.ask("other", &format!("o{i}"), &old)).0, "committed");

        t.service().open("demo").unwrap();
        let again = t.ask("demo", request, &old);
        assert_eq!(stored(&again).0, if is_stored { "replayed" } else { "committed" });
        if request == "old" {
            assert_eq!(stored(&again).1, first);
        }
        t.drained();
    }

    // A reply decided before the hold may still go out, but the project is not drained until it has.
    t.script.pause(Step::Sending);
    let mut client = t.submit("demo", "sending", &old);
    t.script.reached();
    assert_eq!(t.service().hold("demo").unwrap(), 1);
    t.script.go();
    assert_eq!(stored(&client.line()).0, "committed");
    until("drain", || t.service().hold("demo").unwrap() == 0);
}

#[test]
fn cancellation_and_deadlines_count_only_before_commit() {
    let mut t = Fixture::new("cancel", SLOW);
    let text = note("text", "");
    let cancelled = || until("cancel", || t.state().requests.values().any(|r| r.cancelled));
    for (step, request, is_stored) in
        [(Step::Prepared, "early", false), (Step::Committing, "late", true)]
    {
        let before = t.titles().len();
        t.script.pause(step);
        let client = t.submit("demo", request, &text);
        t.script.reached();
        // One waiting request goes away too, and gives back its place.
        let queued = t.submit("demo", "queued", &text);
        t.waiting(0, 1);
        drop(queued);
        t.waiting(0, 0);
        until("place", || t.state().requests.len() == 1);
        drop(client);
        cancelled();
        t.script.go();
        t.drained();
        assert_eq!(t.titles().len(), before + usize::from(is_stored));
        // The client cannot tell, so it asks again.
        let again = t.ask("demo", request, &text);
        assert_eq!(stored(&again).0, if is_stored { "replayed" } else { "committed" });
        t.drained();
    }
    t.stop().unwrap();

    t.limits.total = Duration::from_secs(2);
    t.start();
    t.open();
    let late = "not_run\tout of time";
    let passed = |t: &Fixture| {
        until("deadline", || {
            let now = Instant::now();
            t.state().requests.values().all(|r| now >= r.deadline)
        })
    };
    t.script.pause(Step::Prepared);
    let mut client = t.submit("demo", "slow", &text);
    t.script.reached();
    passed(&t);
    t.script.go();
    assert_eq!(client.line(), late);
    t.drained();

    t.script.pause(Step::Committing);
    let mut client = t.submit("demo", "kept", &text);
    t.script.reached();
    let mut queued = t.submit("demo", "queued", &text);
    assert_eq!(queued.line(), late);
    passed(&t);
    t.script.go();
    assert_eq!(stored(&client.line()).0, "committed");
    t.drained();
    let receipts = "SELECT count(*) FROM receipt WHERE CAST(request AS TEXT) IN ('4:demoslow','4:demoqueued')";
    assert_eq!(t.raw(receipts), ["0"]);
}

#[test]
fn doubt_about_the_store_halts_every_write() {
    let mut t = Fixture::new("doubt", SLOW);
    let text = note("text", "");
    // A busy store leaves no doubt.
    *t.script.fault.lock().unwrap() = Some((false, 5));
    assert_eq!(t.ask("demo", "busy", &text), "not_run\tstore is busy");
    assert_eq!(stored(&t.ask("demo", "busy", &text)).0, "committed");

    *t.script.fault.lock().unwrap() = Some((true, 10));
    t.script.pause(Step::Committing);
    let mut client = t.submit("demo", "doubt", &text);
    t.script.reached();
    let mut queued = t.submit("other", "queued", &text);
    t.waiting(1, 1);
    t.script.go();
    assert_eq!(client.line(), "unknown\tretry with the same request id and record");
    let halted = "not_run\tservice halted";
    assert_eq!(queued.line(), halted);
    assert_eq!(t.header(&header("demo", "doubt", 9)).1, halted);
    assert_eq!(t.service().open("demo").unwrap_err().text, "service halted");
    t.drained();
    assert_eq!(t.stop().unwrap_err().text, "service had halted, check the store");

    // A restart is held, and knows nothing of the queue. The retry finds the stored write.
    t.start();
    assert_eq!(t.header(&header("demo", "doubt", 9)).1, HOLD);
    t.open();
    assert_eq!(stored(&t.ask("demo", "doubt", &text)).0, "replayed");
    assert_eq!(stored(&t.ask("other", "queued", &text)).0, "committed");

    // So does a store whose files are no longer safe to open.
    let extra = t.root.join("extra");
    fs::hard_link(t.store().join("store.db"), &extra).unwrap();
    assert_eq!(t.ask("demo", "linked", &text), "not_run\tstore is not safe to open");
    assert_eq!(t.header(&header("other", "linked", 9)).1, halted);
    fs::remove_file(&extra).unwrap();
    assert!(t.stop().is_err());
}

#[test]
fn one_service_owns_the_store_and_stops_cleanly() {
    let mut t = Fixture::new("own", SLOW);
    let text = |t: &Fixture, socket: &str| t.launch(socket, me()).err().unwrap().text;
    assert_eq!(text(&t, "second"), "store is in use by another queue service");
    assert!(!t.root.join("second").exists());

    // Stopping ends the queue, but not a commit that has begun.
    t.script.pause(Step::Committing);
    let mut running = t.submit("demo", "running", &note("running", ""));
    t.script.reached();
    let mut queued = t.submit("demo", "queued", &note("queued", ""));
    t.waiting(0, 1);
    let service = t.service.take().unwrap();
    let stopping = thread::spawn(move || service.stop());
    assert_eq!(queued.line(), "not_run\tservice is stopping");
    assert!(!stopping.is_finished());
    t.script.go();
    assert_eq!(stored(&running.line()).0, "committed");
    stopping.join().unwrap().unwrap();
    assert!(!t.root.join("run").exists());
    assert_eq!(t.titles(), ["seed", "seed", "running"]);

    // Nothing is opened or replayed by itself.
    t.start();
    assert_eq!(t.header(&header("demo", "queued", 9)).1, HOLD);
    t.open();
    assert_eq!(stored(&t.ask("demo", "queued", &note("queued", ""))).0, "committed");
    t.stop().unwrap();

    // What is already there is neither used nor removed.
    fs::create_dir(t.root.join("run")).unwrap();
    fs::write(t.root.join("run/queue.sock"), "kept").unwrap();
    assert_eq!(text(&t, "run"), "socket directory exists or cannot be created");
    assert_eq!(fs::read(t.root.join("run/queue.sock")).unwrap(), b"kept");

    let mode = |path: &Path, mode| {
        fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
    };
    mode(&t.root, 0o770);
    let parent = "only you may own and write to the socket directory's parent";
    assert_eq!(text(&t, "new"), parent);
    mode(&t.root, 0o700);
    mode(&t.store(), 0o750);
    assert_eq!(text(&t, "new"), "only you may own and enter the store directory");
    mode(&t.store(), 0o700);
    for (projects, error) in [
        (vec![], "name 1 to 8 different projects"),
        (vec!["demo"; 2], "name 1 to 8 different projects"),
        (vec!["demo", "absent"], "unknown project"),
    ] {
        t.projects = projects.into_iter().map(String::from).collect();
        assert_eq!(text(&t, "new"), error);
    }
    assert!(!t.root.join("new").exists());
}

#[test]
fn dropping_the_service_drains_before_it_releases_the_store() {
    let mut t = Fixture::new("drop", SLOW);
    let before = t.titles();
    let record = note("late", "");
    let (mut client, answer) = t.header(&header("demo", "late", record.len()));
    assert_eq!(answer, "go");
    let service = t.service.take().unwrap();
    let shared = service.shared.clone();
    let dropping = thread::spawn(move || drop(service));
    until("stop", || shared.lock().stopping);
    // The admitted client keeps the store locked, and can no longer write.
    let taken = t.launch("next", me()).err().unwrap().text;
    assert_eq!(taken, "store is in use by another queue service");
    assert!(!dropping.is_finished());
    client.send(record.as_bytes());
    assert_eq!(client.line(), "not_run\tservice is stopping");
    dropping.join().unwrap();
    assert!(!t.root.join("run").exists());
    t.start();
    assert_eq!(t.titles(), before);
    t.open();
    assert_eq!(stored(&t.ask("demo", "late", &record)).0, "committed");

    t.stop().unwrap();

    // If the writer fails, every client still gets an answer, and the stop is not clean.
    t.start();
    t.open();
    *t.script.fault.lock().unwrap() = Some((true, 0));
    t.script.pause(Step::Committing);
    let mut running = t.submit("demo", "broken", &record);
    t.script.reached();
    let mut queued = t.submit("demo", "queued", &record);
    t.waiting(0, 1);
    t.script.go();
    assert_eq!(running.line(), "unknown\tretry with the same request id and record");
    assert_eq!(queued.line(), "not_run\tservice halted");
    assert_eq!(t.stop().unwrap_err().text, "a service thread failed, check the store");
    t.start();
    t.open();
    assert_eq!(stored(&t.ask("demo", "broken", &record)).0, "replayed");
    t.stop().unwrap();
}

#[test]
fn a_replaced_store_is_never_written() {
    let mut t = Fixture::new("moved", SLOW);
    let text = note("text", "");
    let (away, unsafe_store) = (t.root.join("away"), "not_run\tstore is not safe to open");
    // Moved while a write is ready to commit.
    t.script.pause(Step::Prepared);
    let mut client = t.submit("demo", "ready", &text);
    t.script.reached();
    fs::rename(t.store(), &away).unwrap();
    t.script.go();
    assert_eq!(client.line(), unsafe_store);
    assert_eq!(t.header(&header("demo", "ready", 9)).1, "not_run\tservice halted");
    assert!(t.stop().is_err());
    fs::rename(&away, t.store()).unwrap();
    assert_eq!(t.titles(), ["seed", "seed"]);

    // Replaced by another valid store, which a second service may own.
    t.start();
    t.open();
    fs::rename(t.store(), &away).unwrap();
    t.create();
    let second = t.launch("second", me()).unwrap();
    assert_eq!(t.ask("demo", "after", &text), unsafe_store);
    assert_eq!(t.titles(), ["seed", "seed"]);
    second.stop().unwrap();
    assert_eq!(t.stop().unwrap_err().text, "service had halted, check the store");

    // A file that cannot be checked is as bad. Only the sidecars may be missing.
    t.start();
    t.open();
    fs::rename(t.store().join("store.db"), t.root.join("lost")).unwrap();
    assert_eq!(t.ask("demo", "missing", &text), unsafe_store);
    assert!(t.stop().is_err());
}

#[test]
fn only_the_services_own_socket_is_removed() {
    let mut t = Fixture::new("socket", SLOW);
    let (run, away) = (t.root.join("run"), t.root.join("away"));
    let path = run.join("queue.sock");
    let dirty = "socket directory was not cleaned up";
    // The socket was replaced by a file, then by another socket.
    fs::remove_file(&path).unwrap();
    fs::write(&path, "sentinel").unwrap();
    assert_eq!(t.stop().unwrap_err().text, dirty);
    assert_eq!(fs::read(&path).unwrap(), b"sentinel");
    fs::remove_dir_all(&run).unwrap();
    t.start();
    fs::remove_file(&path).unwrap();
    let other = UnixListener::bind(&path).unwrap();
    assert_eq!(t.stop().unwrap_err().text, dirty);
    assert!(UnixStream::connect(&path).is_ok());
    drop(other);
    fs::remove_dir_all(&run).unwrap();

    // The directory was moved, and another took its place.
    t.start();
    fs::rename(&run, &away).unwrap();
    fs::create_dir(&run).unwrap();
    fs::write(&path, "sentinel").unwrap();
    assert_eq!(t.stop().unwrap_err().text, dirty);
    assert_eq!(fs::read(&path).unwrap(), b"sentinel");
    assert!(away.join("queue.sock").exists());
    fs::remove_dir_all(&run).unwrap();

    // Something else was put beside the socket.
    t.start();
    fs::write(run.join("beside"), "sentinel").unwrap();
    assert_eq!(t.stop().unwrap_err().text, dirty);
    assert_eq!(fs::read(run.join("beside")).unwrap(), b"sentinel");

    // A socket that cannot be bound, because its path is too long, leaves nothing and frees the store.
    let long = "x".repeat(120);
    assert_eq!(t.launch(&long, me()).err().unwrap().text, "cannot create socket");
    assert!(!t.root.join(&long).exists());
    t.launch("last", me()).unwrap().stop().unwrap();
}

#[test]
fn a_lost_client_is_noticed_just_before_commit() {
    // The waiting thread never polls here, so only the last look before the decision can notice.
    let t = Fixture::new("peek", Limits { poll: PATIENCE, ..SLOW });
    let before = t.titles();
    for close in [false, true] {
        t.script.pause(Step::Prepared);
        let mut client = t.submit("demo", "gone", &note("gone", ""));
        t.script.reached();
        if close {
            drop(client);
            assert!(t.state().requests.values().all(|r| !r.cancelled));
            t.script.go();
        } else {
            client.send(b"x");
            assert!(t.state().requests.values().all(|r| !r.cancelled));
            t.script.go();
            assert_eq!(client.line(), "not_run\tcancelled");
        }
        t.drained();
        assert_eq!(t.titles(), before);
    }
}

#[test]
fn even_the_last_byte_must_be_in_time() {
    let short = Duration::from_secs(1);
    let late = "not_run\tout of time";
    let mut t = Fixture::new("last", Limits { header: short, ..SLOW });
    let before = t.titles();
    // The whole header arrives in time, but is looked at too late.
    t.script.pause(Step::Received);
    let mut client = t.connect();
    client.send(header("demo", "r", 9).as_bytes());
    t.script.reached();
    thread::sleep(short);
    t.script.go();
    assert_eq!(client.line(), late);
    t.drained();
    t.stop().unwrap();

    t.limits = Limits { record: short, ..SLOW };
    t.start();
    t.open();
    let record = note("late", "");
    let (mut client, answer) = t.header(&header("demo", "r", record.len()));
    assert_eq!(answer, "go");
    t.script.pause(Step::Received);
    client.send(record.as_bytes());
    t.script.reached();
    thread::sleep(short);
    t.script.go();
    assert_eq!(client.line(), late);
    t.drained();
    assert_eq!(t.titles(), before);
}
