//! In-process checks on disposable synthetic stores. Failures that need a faulty disk are injected at COMMIT.
use super::*;

struct Temp(PathBuf);
impl Temp {
    /// A new store in a new private directory, removed at the end of the test.
    fn store(name: &str) -> Self {
        let root = std::env::temp_dir().join(format!("rkb-{name}-{}", std::process::id()));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        let temp = Temp(root);
        create(&temp.dir()).unwrap();
        temp
    }
    fn dir(&self) -> PathBuf {
        self.0.join("store")
    }
    fn open(&self, scope: Option<&str>) -> Session {
        Session::open(&self.dir(), scope, true).unwrap()
    }
    fn put(&self, scope: Option<&str>, request: &str, input: &str) -> Outcome {
        self.open(scope).write(request, input)
    }
    fn read(&self, scope: Option<&str>, query: Query) -> Result<Vec<String>> {
        Session::open(&self.dir(), scope, false)?.read(query)
    }
    fn raw(&self, sql: &str) -> Vec<String> {
        let db = Db::open(&self.dir().join("store.db"), true, false).unwrap();
        let rows = db.query(sql).unwrap();
        db.end().unwrap();
        rows
    }
    /// Runs a command whose connection cannot close, then releases that connection.
    fn stuck<T>(&self, scope: Option<&str>, run: impl FnOnce(Session) -> T) -> T {
        let session = self.open(scope);
        let obstruction = session.db.obstruct();
        let result = run(session);
        drop(obstruction);
        self.quiet();
        result
    }
    /// Leaving WAL mode needs the store to itself, so this fails if any connection or lock remains.
    fn quiet(&self) {
        let modes = self.raw("PRAGMA journal_mode=DELETE; PRAGMA journal_mode=WAL");
        assert_eq!(modes, ["delete", "wal"]);
    }
    fn counts(&self) -> Vec<String> {
        self.raw(
            "SELECT count(*) FROM project; SELECT count(*) FROM record; SELECT count(*) FROM revision;
             SELECT count(*) FROM edge; SELECT count(*) FROM receipt; SELECT count(*) FROM search;
             SELECT coalesce(sum(head),0) FROM record",
        )
    }
    /// Checks that a write was refused by RKB's own rules, and left nothing behind.
    fn refuses(&self, scope: Option<&str>, request: &str, input: &str, text: &str) {
        let before = self.counts();
        assert_eq!(self.put(scope, request, input), Outcome::Rejected(text.into()));
        self.quiet();
        assert_eq!(self.counts(), before, "{text}");
    }
}
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn committed(outcome: Outcome) -> Receipt {
    match outcome {
        Outcome::Committed(receipt) => receipt,
        other => panic!("{other:?}"),
    }
}
fn code(outcome: &Outcome) -> Option<i32> {
    match outcome {
        Outcome::Rejected(e) | Outcome::Unknown(e) => e.code,
        other => panic!("{other:?}"),
    }
}
fn fault(code: i32) -> Error {
    Error {
        code: Some(code),
        text: "injected".into(),
    }
}
fn record(kind: &str, text: &str, more: &str) -> String {
    format!(r#"{{"kind":"{kind}","title":"Synthetic","text":"{text}"{more}}}"#)
}
fn demo(kind: &str, text: &str, more: &str) -> String {
    record(kind, text, &format!(r#","project":"demo"{more}"#))
}
fn pin(rel: &str, to: &Receipt) -> String {
    format!(
        r#","pins":[{{"rel":"{rel}","uid":"{}","revision":{}}}]"#,
        to.uid, to.revision
    )
}
fn page(limit: usize, offset: usize) -> Page {
    Page { limit, offset }
}

#[test]
fn writes_replays_and_refusals_share_a_process() {
    let t = Temp::store("sequence");
    let source = demo("work", "alpha particles", "");
    let work = committed(t.put(None, "1", &source));
    t.quiet();
    let locator = r#","body":{"locator":"p. 9"}"#;
    let quote = demo("passage", "alpha quoted", &(pin("quotes", &work) + locator));
    let passage = committed(t.put(None, "2", &quote));
    t.quiet();

    let before = t.counts();
    assert_eq!(t.put(None, "1", &source), Outcome::Replayed(work.clone()));
    t.quiet();
    assert_eq!(t.counts(), before);
    t.refuses(None, "1", &quote, "request id reused with different data");
    t.refuses(None, "3", "{", "invalid JSON");
    t.refuses(None, "3", &demo("other", "x", ""), "invalid record");
    t.refuses(None, "3", &demo("claim", "x", ""), "missing basis, check outcome or passage locator");
    let claim = committed(t.put(None, "3", &demo("claim", "x", &pin("basis", &passage))));
    t.quiet();
    assert_ne!(claim.uid, passage.uid);

    // A revision moves the head, makes old pins stale, and leaves the first receipt alone.
    let edit = format!(r#","uid":"{}","expected":1"#, work.uid);
    let edit = demo("work", "revised", &edit);
    let revised = committed(t.put(None, "4", &edit));
    assert_eq!((&revised.uid, revised.revision), (&work.uid, 2));
    t.refuses(None, "5", &edit, "CONFLICT: stale revision, imported record or unknown id");
    t.refuses(None, "5", &demo("note", "x", &pin("context", &work)), "invalid or stale pin");
    assert_eq!(t.put(None, "1", &source), Outcome::Replayed(work.clone()));
    committed(t.put(None, "5", &demo("note", "x", &pin("context", &revised))));
    let links = t.read(None, Query::Links { uid: &passage.uid, page: page(20, 0) }).unwrap();
    assert_eq!(links.len(), 2);
    let stale = |row: &&String| row.contains(r#""stale":1"#) && row.contains(&work.uid);
    assert_eq!(links.iter().filter(stale).count(), 1);
    t.quiet();
}

#[test]
fn scopes_keys_and_limits_hold() {
    let t = Temp::store("scopes");
    let plain = record("note", "same", "");
    let first = committed(t.put(None, "k", &demo("note", "same", "")));
    let elsewhere = record("note", "apart", r#","project":"other""#);
    let foreign = committed(t.put(None, "o", &elsewhere));
    // One request ID is three requests: unscoped, and in each project.
    let mine = committed(t.put(Some("demo"), "k", &plain));
    let theirs = committed(t.put(Some("other"), "k", &plain));
    assert!(first.uid != mine.uid && mine.uid != theirs.uid && theirs.uid != first.uid);
    for (scope, receipt) in [(Some("demo"), &mine), (Some("other"), &theirs)] {
        let padded = format!(" \n{plain}\t ");
        assert_eq!(t.put(scope, "k", &padded), Outcome::Replayed(receipt.clone()));
        t.refuses(scope, "k", &plain.replace(':', ": "), "request id reused with different data");
    }
    let edit = format!(r#","uid":"{}","expected":1"#, foreign.uid);
    let conflict = "CONFLICT: stale revision, imported record or unknown id";
    t.refuses(Some("demo"), "x", &record("note", "x", &edit), conflict);
    t.refuses(Some("demo"), "x", &record("note", "x", &pin("context", &foreign)), "invalid or stale pin");
    t.refuses(Some("demo"), "x", &demo("note", "x", ""), "invalid record");
    t.refuses(Some("demo"), "a b", &plain, "invalid request id");
    t.refuses(None, "", &plain, "invalid request id");
    t.refuses(None, &"x".repeat(129), &plain, "invalid request id");
    let full = plain.clone() + &" ".repeat(MAX_INPUT - plain.len());
    t.refuses(Some("demo"), "full", &(full.clone() + " "), "input too large");
    committed(t.put(Some("demo"), "full", &full));

    let search = |project, limit| Query::Search { project, phrase: "same", kind: None, page: page(limit, 0) };
    assert_eq!(t.read(Some("demo"), search("demo", 200)).unwrap().len(), 3);
    assert_eq!(t.read(Some("demo"), search("demo", 1)).unwrap().len(), 1);
    assert!(t.read(Some("demo"), search("other", 20)).unwrap().is_empty());
    assert!(t.read(Some("demo"), Query::History { uid: &foreign.uid }).unwrap().is_empty());
    let refused = |scope, query| t.read(scope, query).unwrap_err().text;
    assert_eq!(refused(None, search("demo", 201)), "number out of range");
    assert_eq!(refused(None, Query::Show { uid: &mine.uid, revision: Some(0) }), "number out of range");
    assert_eq!(refused(Some("demo"), Query::Doctor), "command not available with --project");
    assert_eq!(refused(Some("none"), Query::Stats), "unknown project");
    t.quiet();
}

#[test]
fn reads_and_the_write_probe_release_the_store() {
    let t = Temp::store("reads");
    let note = committed(t.put(None, "1", &demo("note", "words", "")));
    let uid = &note.uid;
    let before = t.counts();
    let probe = t.open(Some("demo")).read(Query::Projects).unwrap();
    assert_eq!(probe, [r#"{"project":"demo","title":"demo","access":"write"}"#]);
    t.quiet();
    for (query, rows) in [
        (Query::Projects, 1),
        (Query::Stats, 1),
        (Query::Doctor, 1),
        (Query::Search { project: "demo", phrase: "words", kind: Some("note"), page: page(20, 0) }, 1),
        (Query::List { project: "demo", kind: Some("work"), page: page(20, 0) }, 0),
        (Query::Show { uid, revision: None }, 1),
        (Query::Show { uid, revision: Some(2) }, 0),
        (Query::History { uid }, 1),
        (Query::Links { uid, page: page(20, 0) }, 0),
    ] {
        assert_eq!(t.read(None, query).unwrap().len(), rows);
        t.quiet();
    }
    // Doctor fails inside its transaction.
    t.raw("DELETE FROM search");
    assert_eq!(t.read(None, Query::Doctor), Err("integrity failure".into()));
    t.quiet();
    t.raw("INSERT INTO search(rowid,title,text) SELECT id,title,text FROM revision");
    assert_eq!(t.counts(), before);
    committed(t.put(None, "2", &demo("note", "more", "")));
}

#[test]
fn failures_before_commit_store_nothing() {
    let t = Temp::store("before");
    let note = demo("note", "words", "");
    let before = t.counts();
    // ABORT leaves the transaction open. ROLLBACK makes SQLite end it by itself.
    for action in ["ABORT", "ROLLBACK"] {
        t.raw(&format!(
            "CREATE TRIGGER forced BEFORE INSERT ON receipt BEGIN SELECT raise({action},'forced'); END"
        ));
        let expected = Error { code: Some(19), text: "forced".into() };
        assert_eq!(t.put(None, "1", &note), Outcome::Rejected(expected));
        t.quiet();
        t.raw("DROP TRIGGER forced");
        assert_eq!(t.counts(), before);
    }
    let other = Db::open(&t.dir().join("store.db"), true, false).unwrap();
    other.query("BEGIN IMMEDIATE").unwrap();
    let busy = t.put(None, "1", &note);
    assert!(matches!(busy, Outcome::Rejected(_)) && code(&busy) == Some(5));
    other.end().unwrap();
    assert_eq!(t.counts(), before);
    committed(t.put(None, "1", &note));
    t.quiet();
}

#[test]
fn a_refused_commit_is_rolled_back() {
    let t = Temp::store("refused");
    let note = demo("note", "words", "");
    committed(t.put(None, "0", &note));
    // A record without a revision breaks a deferred key, which only COMMIT checks. It leaves the transaction open.
    t.raw(
        "CREATE TRIGGER broken AFTER INSERT ON receipt BEGIN
         INSERT INTO record(project,kind,origin) VALUES('demo','note','local'); END",
    );
    let before = t.counts();
    let refused = t.put(None, "1", &note);
    assert!(matches!(refused, Outcome::Rejected(_)) && code(&refused) == Some(19));
    t.quiet();
    assert_eq!(t.counts(), before);
    t.raw("DROP TRIGGER broken");
    committed(t.put(None, "1", &note));
}

#[test]
fn uncertain_commits_are_looked_up_or_unknown() {
    let t = Temp::store("uncertain");
    let note = demo("note", "words", "");

    // Stored, but reported as a disk error: unknown until the same request is sent again.
    let lost = t.open(None).write_with("a", &note, |db| {
        db.query("COMMIT")?;
        Err(fault(10))
    });
    assert_eq!(lost, Outcome::Unknown(fault(10)));
    t.quiet();
    assert!(matches!(t.put(None, "a", &note), Outcome::Replayed(_)));

    // Stored, but reported as busy: the lookup finds it.
    let found = t.open(None).write_with("b", &note, |db| {
        db.query("COMMIT")?;
        Err(fault(5))
    });
    assert!(matches!(found, Outcome::Replayed(_)));
    t.quiet();
    assert_eq!(t.put(None, "b", &note), found);

    // Not stored.
    let before = t.counts();
    let lost = t.open(None).write_with("c", &note, |_| Err(fault(10)));
    assert_eq!(lost, Outcome::Unknown(fault(10)));
    t.quiet();
    let busy = t.open(None).write_with("c", &note, |_| Err(fault(5)));
    assert_eq!(busy, Outcome::Rejected(fault(5)));
    t.quiet();
    let open = t.open(None).write_with("c", &note, |_| Ok(()));
    assert_eq!(open, Outcome::Unknown("transaction still open after commit".into()));
    t.quiet();
    assert_eq!(t.counts(), before);
    committed(t.put(None, "c", &note));

    // Another writer takes the request ID before the lookup.
    let taken = t.open(None).write_with("d", &note, |db| {
        db.query("ROLLBACK")?;
        committed(t.put(None, "d", &demo("note", "different", "")));
        Err(fault(5))
    });
    let reused = "request id reused with different data";
    assert_eq!(taken, Outcome::Unknown(reused.into()));
    t.refuses(None, "d", &note, reused);
}

#[test]
fn a_failed_close_is_never_a_clean_result() {
    let t = Temp::store("close");
    let note = demo("note", "words", "");
    let unknown = |outcome: Outcome| {
        assert!(matches!(outcome, Outcome::Unknown(_)) && code(&outcome) == Some(5), "{outcome:?}");
    };
    unknown(t.stuck(None, |s| s.write("1", &note)));
    assert!(matches!(t.put(None, "1", &note), Outcome::Replayed(_)));
    let before = t.counts();
    unknown(t.stuck(None, |s| s.write("1", &note)));
    unknown(t.stuck(None, |s| s.write("2", "{")));
    unknown(t.stuck(None, |s| s.write_with("2", &note, |_| Err(fault(5)))));
    let read = t.stuck(Some("demo"), |s| s.read(Query::Projects));
    assert_eq!(read.unwrap_err().code, Some(5));
    assert_eq!(t.counts(), before);
    committed(t.put(None, "2", &note));
}

#[test]
fn damaged_receipts_are_unknown() {
    let t = Temp::store("damaged");
    let note = demo("note", "words", "");
    let stored = committed(t.put(None, "1", &note));
    let damaged = Outcome::Unknown("receipt without its revision".into());
    // First the revision is missing, then the record too.
    for change in ["n=99", "id=99"] {
        t.raw(&format!("PRAGMA foreign_keys=OFF; UPDATE receipt SET {change}"));
        assert_eq!(t.put(None, "1", &note), damaged);
        t.refuses(None, "1", &demo("note", "x", ""), "request id reused with different data");
    }
    t.raw("UPDATE receipt SET id=1,n=1");
    assert_eq!(t.put(None, "1", &note), Outcome::Replayed(stored.clone()));
    // So is a receipt newer than its record's head, and one that cannot be read.
    let edit = demo("note", "edited", &format!(r#","uid":"{}","expected":1"#, stored.uid));
    let edited = committed(t.put(None, "e", &edit));
    t.raw("DROP TRIGGER strict_head; UPDATE record SET head=1");
    assert_eq!(t.put(None, "e", &edit), damaged);
    t.raw("UPDATE record SET head=2; ALTER TABLE receipt RENAME TO lost");
    let unread = t.put(None, "e", &edit);
    assert!(matches!(unread, Outcome::Unknown(_)) && code(&unread) == Some(1));
    t.raw("ALTER TABLE lost RENAME TO receipt");
    assert_eq!(t.put(None, "e", &edit), Outcome::Replayed(edited));
    // The lookup after a failed commit meets the same damage.
    let lookup = t.open(None).write_with("2", &note, |db| {
        db.query("ROLLBACK")?;
        t.raw(&format!("PRAGMA foreign_keys=OFF; INSERT INTO receipt VALUES('2',{},99,1)", q(&note)));
        Err(fault(5))
    });
    assert_eq!(lookup, damaged);
    t.quiet();
    // It also refuses files that a session would not open.
    let extra = t.0.join("extra");
    let linked = t.open(None).write_with("3", &note, |db| {
        db.query("COMMIT")?;
        fs::hard_link(t.dir().join("store.db"), &extra).unwrap();
        Err(fault(5))
    });
    assert_eq!(linked, Outcome::Unknown("linked or special store file refused".into()));
    fs::remove_file(&extra).unwrap();
    assert!(matches!(t.put(None, "3", &note), Outcome::Replayed(_)));
    t.quiet();
}

#[test]
fn receipts_keep_exact_values_and_need_a_writable_session() {
    let t = Temp::store("exact");
    let note = demo("note", "words", "");
    committed(t.put(None, "1", &note));
    let before = t.counts();
    for request in ["1", "fresh"] {
        let reader = Session::open(&t.dir(), None, false).unwrap();
        assert_eq!(reader.write(request, &note), Outcome::Rejected("session is read-only".into()));
        t.quiet();
    }
    assert_eq!(t.counts(), before);

    // The schema allows any text as a UID, and revisions beyond 32 bits.
    t.raw(
        r#"DROP TRIGGER sequential; BEGIN;
        INSERT INTO record(uid,project,kind,origin,head) VALUES('a"\'||char(9),'demo','note','local',5000000000);
        INSERT INTO revision(id,n,title,text,body) VALUES(last_insert_rowid(),5000000000,'x','x','{}'); COMMIT;
        BEGIN; INSERT INTO record(uid,project,kind,origin) VALUES('a'||char(0)||'b','demo','note','local');
        INSERT INTO revision(id,n,title,text,body) VALUES(last_insert_rowid(),1,'x','x','{}');
        INSERT INTO receipt SELECT 'nul','{}',id,1 FROM record WHERE uid='a'||char(0)||'b'; COMMIT"#,
    );
    let edit = demo("note", "edited", r#","uid":"a\"\\\t","expected":5000000000"#);
    let edited = committed(t.put(None, "2", &edit));
    assert_eq!((edited.uid.as_str(), edited.revision), ("a\"\\\t", 5_000_000_001));
    assert_eq!(edited.json, r#"{"uid":"a\"\\\t","revision":5000000001}"#);
    assert_eq!(t.put(None, "2", &edit), Outcome::Replayed(edited));
    let Outcome::Replayed(nul) = t.put(None, "nul", "{}") else {
        panic!("not replayed");
    };
    assert_eq!(nul.uid, "a\0b");
    let json = "SELECT json_object('uid',uid,'revision',1) FROM record WHERE uid='a'||char(0)||'b'";
    assert_eq!([nul.json], t.raw(json).as_slice());
    t.quiet();
}

/// The frame of a PDF, which is all that is checked.
fn paper(text: &str) -> Vec<u8> {
    let body = format!("%PDF-1.4\n% {text}\n");
    format!("{body}xref\n0 1\n0000000000 65535 f \ntrailer<</Size 1>>\nstartxref\n{}\n%%EOF\n", body.len()).into_bytes()
}
fn attachment(work: &Receipt, digest: &str) -> String {
    record("note", "PDF", &format!(r#","body":{{"pdf":{{"name":"a.pdf","sha256":"{digest}"}}}}{}"#, pin("context", work)))
}

#[test]
fn digests_match_the_published_ones() {
    let digest = |data: &[u8]| papers::sha256(data);
    assert_eq!(digest(b""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    assert_eq!(digest(b"abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    let long = b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
    assert_eq!(digest(long), "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
    assert_eq!(
        digest(&vec![b'a'; 1_000_000]),
        "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"
    );
}

#[test]
fn an_attachment_is_stored_with_its_record_or_not_at_all() {
    let t = Temp::store("attach");
    let demo = Some("demo");
    committed(t.put(None, "seed", &self::demo("note", "seed", "")));
    let work = committed(t.put(demo, "work", &record("work", "paper", "")));
    let other = committed(t.put(demo, "other", &record("work", "other paper", "")));
    let inbox = t.dir().join("inbox/demo");
    fs::create_dir_all(&inbox).unwrap();
    let data = paper("one");
    fs::write(inbox.join("a.pdf"), &data).unwrap();
    let digest = papers::sha256(&data);
    let input = attachment(&work, &digest);
    let attach = |request: &str, input: &str| t.open(demo).acting(Act::Attach).write(request, input);
    let count = || t.raw("SELECT count(*) FROM document; SELECT count(*) FROM attachment");

    // A failed commit leaves only the file, which no record lists and the retry uses.
    let before = t.counts();
    let full = t.open(demo).acting(Act::Attach).write_with("a", &input, |_| Err(fault(5)));
    assert_eq!(code(&full), Some(5));
    assert_eq!((t.counts(), count()), (before, vec!["0".into(), "0".into()]));
    let saved = t.dir().join("documents").join(&digest);
    assert_eq!(fs::read(&saved).unwrap(), data);
    let done = committed(attach("a", &input));
    assert_eq!(count(), ["1", "1"]);
    // A plain write takes the request ID after a commit that failed. It stored the same record, but no PDF.
    let reused = "request id reused with different data";
    let taken = t.open(demo).acting(Act::Attach).write_with("taken", &attachment(&other, &digest), |db| {
        db.query("ROLLBACK")?;
        committed(t.put(demo, "taken", &attachment(&other, &digest)));
        Err(fault(5))
    });
    assert_eq!(taken, Outcome::Unknown(reused.into()));
    assert_eq!(attach("taken", &attachment(&other, &digest)), Outcome::Rejected(reused.into()));
    assert_eq!(count(), ["1", "1"]);
    // If the commit did store it, or another attachment did, that is found.
    let found = t.open(demo).acting(Act::Attach).write_with("found", &attachment(&other, &digest), |db| {
        db.query("COMMIT")?;
        Err(fault(5))
    });
    assert!(matches!(found, Outcome::Replayed(_)));
    assert_eq!((attach("found", &attachment(&other, &digest)), count()), (found, vec!["1".into(), "2".into()]));
    t.quiet();
    // A lost reply is settled by the same request, without the inbox.
    fs::remove_dir_all(t.dir().join("inbox")).unwrap();
    assert_eq!(attach("a", &input), Outcome::Replayed(done.clone()));
    assert!(t.read(None, Query::Doctor).is_ok());

    // Only a new note with exactly this content is an attachment.
    let context = pin("context", &work);
    let revision = format!(r#","uid":"{}","expected":1}}"#, done.uid);
    for bad in [
        record("note", "x", &context),
        input.replace("note", "question"),
        input.replace(&digest, &digest.to_uppercase()),
        input.replace(&digest, "../../store.db"),
        input.replace(r#""name":"#, r#""path":"#),
        input.replace(r#"{"pdf""#, r#"{"more":1,"pdf""#),
        attachment(&done, &digest),
        format!("{}{revision}", &input[..input.len() - 1]),
    ] {
        assert_eq!(attach("bad", &bad), Outcome::Rejected("invalid attachment".into()), "{bad}");
    }
    t.quiet();
    // Neither a reader nor an unscoped session sees the inbox.
    assert!(t.read(demo, Query::Inbox { offset: 0 }).is_err());
    assert!(t.open(None).read(Query::Inbox { offset: 0 }).is_err());
    let end = Query::Pdf { uid: &done.uid, offset: data.len() + 1 };
    assert_eq!(t.read(demo, end), Err("number out of range".into()));
    fs::remove_file(saved).unwrap();
    assert_eq!(t.read(None, Query::Doctor), Err("document missing or damaged".into()));
}

#[test]
fn entries_are_checked_whatever_the_client_sends() {
    let t = Temp::store("cite");
    let demo = Some("demo");
    committed(t.put(None, "seed", &self::demo("note", "seed", "")));
    let cite = |request: &str, input: &str| t.open(demo).acting(Act::Cite).write(request, input);
    let entry = |more: &str| record("work", "x", &format!(r#","body":{{"csl":{{"type":"book","title":"Synthetic"{more}}}}}"#));
    let first = committed(cite("a", &entry(r#","DOI":"10.5555/a""#)));
    let before = t.counts();
    for bad in [
        record("work", "x", ""),
        entry("").replace(r#""book","title":"Synthetic""#, r#""book","title":"Other""#),
        entry("").replace("csl", "cls"),
        entry(r#","DOI":"10.5555/A""#),
        entry(r#","DOI":"https://doi.org/10.5555/b""#),
        entry(r#","DOI":["10.5555/b"]"#),
        entry(r#","citation-key":1"#),
        entry("").replace("work", "question"),
        entry("").replace("work", "note"),
    ] {
        assert_eq!(cite("bad", &bad), Outcome::Rejected("invalid entry".into()), "{bad}");
    }
    let same = Error { code: None, text: format!("DUPLICATE DOI: {}", first.uid) };
    assert_eq!(cite("b", &entry(r#","DOI":"10.5555/a""#)), Outcome::Rejected(same.clone()));
    assert_eq!(t.put(demo, "b", &entry(r#","DOI":"10.5555/a""#)), Outcome::Rejected(same));
    assert_eq!(t.counts(), before);

    // A write from before these rules keeps its receipt, although it could not be made now.
    let old = entry(r#","DOI":"10.5555/old""#);
    let receipt = committed(t.put(demo, "old", &old));
    t.raw(
        "BEGIN; INSERT INTO record(project,kind,origin,external) VALUES('demo','work','zotero','1');
         INSERT INTO revision(id,n,title,text,body) SELECT last_insert_rowid(),1,title,text,body FROM current
           WHERE body->>'$.csl.DOI'='10.5555/old'; COMMIT",
    );
    assert!(matches!(t.put(demo, "new", &old), Outcome::Rejected(_)));
    assert_eq!(t.put(demo, "old", &old), Outcome::Replayed(receipt));
}

#[test]
fn text_is_composed_as_python_does() {
    for (from, to) in [
        ("plain \u{e9}", "plain \u{e9}"),
        ("e\u{301}", "\u{e9}"),
        ("a\u{301}\u{323}", "\u{1ea1}\u{301}"),
        ("c\u{301}\u{327}", "\u{1e09}"),
        ("x\u{302} p\u{304}", "x\u{302} p\u{304}"),
        ("a\u{5ae}\u{301}\u{300}b", "\u{e1}\u{5ae}\u{300}b"),
        ("\u{1112}\u{1161}\u{11ab} \u{d558}\u{11ab} \u{d55c}\u{11ab}", "\u{d55c} \u{d55c} \u{d55c}\u{11ab}"),
        ("\u{212b}\u{fa19}\u{958}", "\u{c5}\u{795e}\u{915}\u{93c}"),
        ("\u{301}e\u{301}\u{301}", "\u{301}\u{e9}\u{301}"),
        ("\u{1d157}\u{1d165}", "\u{1d157}\u{1d165}"),
        ("\u{9c7}\u{9be}\u{9c7}x\u{9be}", "\u{9cb}\u{9c7}x\u{9be}"),
    ] {
        assert_eq!(nfc::nfc(from), to);
        assert_eq!(nfc::nfc(to), to);
    }
}

#[test]
fn only_a_plausible_pdf_is_accepted() {
    let t = Temp::store("frame");
    let demo = Some("demo");
    committed(t.put(None, "seed", &self::demo("note", "seed", "")));
    let inbox = t.dir().join("inbox/demo");
    fs::create_dir_all(&inbox).unwrap();
    let verdict = |data: &[u8]| {
        fs::write(inbox.join("a.pdf"), data).unwrap();
        let row = t.open(demo).read(Query::Inbox { offset: 0 }).unwrap().remove(0);
        row.split_once(r#""problem":"#).unwrap().1.split(',').next().unwrap().trim_matches('"').to_string()
    };
    let good = String::from_utf8(paper("x")).unwrap();
    let place = good.find("xref").unwrap().to_string();
    let end = |target: &str| format!("startxref\n{target}\n%%EOF");
    let stream = "%PDF-1.7\r\n7 0 obj <</Type /XRef/W[1 2 1]>> stream\nx\nendstream endobj\nstartxref\n10\n%%EOF";
    for fine in [
        good.clone(),
        format!("junk\n{good}"),
        format!("junk\n{}", good.replace(&end(&place), &end(&(place.parse::<usize>().unwrap() + 5).to_string()))),
        format!("{good}\n\n"),
        stream.into(),
    ] {
        assert_eq!(verdict(fine.as_bytes()), "null", "{fine}");
    }
    for bad in ["%%EOFstartxref%PDF-", "", "%PDF-", "%PDF-x.y\n", "%PDF-1.45", "%PDF-9.1\n"] {
        assert_eq!(verdict(bad.as_bytes()), "not a PDF", "{bad}");
    }
    for bad in [
        "%PDF-1.4\n%%EOF\nstartxref\n9\n".to_string(),
        good.replace(&end(&place), &end("")),
        good.replace(&end(&place), &end("x")),
        good.replace(&end(&place), &end("0")),
        good.replace(&end(&place), &end("5")),
        good.replace(&end(&place), &end("99999")),
        good.replace(&end(&place), &end("99999999999999999999999")),
        good.replace(&end(&place), &end(&format!("{place} more"))),
        good.replace("trailer", "trialer"),
        good.replace("0 1\n", "0 2\n"),
        good.replace("0 1\n", "0\n"),
        good.replace("65535 f", "65535 x"),
        good.replace("trailer<<", "trailer"),
        good.replace("0 1\n0000000000 65535 f", "1 some words"),
        stream.replace("/Type /XRef", "/Type/Font/Note/XRef"),
        stream.replace("/XRef", "/XRefs"),
        stream.replace("<</Type", "/Type"),
        good.replace("%%EOF", "%%EO"),
        stream.replace("/XRef", "/Font"),
        stream.replace(" stream\nx\nendstream", ""),
    ] {
        assert_eq!(verdict(bad.as_bytes()), "incomplete or damaged PDF", "{bad}");
    }
}

#[test]
fn a_reference_needs_a_durable_and_checked_file() {
    let t = Temp::store("durable");
    let demo = Some("demo");
    committed(t.put(None, "seed", &self::demo("note", "seed", "")));
    let works: Vec<_> = (0..3)
        .map(|i| committed(t.put(demo, &format!("work-{i}"), &record("work", "paper", ""))))
        .collect();
    let (inbox, folder) = (t.dir().join("inbox/demo"), t.dir().join("documents"));
    fs::create_dir_all(&inbox).unwrap();
    let data = paper("one");
    let digest = papers::sha256(&data);
    let saved = folder.join(&digest);
    fs::write(inbox.join("a.pdf"), &data).unwrap();
    let attach = |request: &str, input: &str| t.open(demo).acting(Act::Attach).write(request, input);
    let refused = |input: &str, why: &str| {
        let before = (t.counts(), t.raw("SELECT count(*) FROM document; SELECT count(*) FROM attachment"));
        assert_eq!(attach("x", input), Outcome::Rejected(why.into()));
        assert_eq!((t.counts(), t.raw("SELECT count(*) FROM document; SELECT count(*) FROM attachment")), before);
    };
    let first = attachment(&works[0], &digest);

    // The file, its name and the directory's name must each be durable, also when an earlier attempt left them.
    let root = t.dir().canonicalize().unwrap();
    for path in [root.clone(), root.join("documents"), root.join("documents").join(&digest)] {
        papers::FAULT.set(Some(path));
        refused(&first, "cannot store the PDF");
        assert!(saved.exists());
        refused(&first, "cannot store the PDF");
    }
    papers::FAULT.set(None);
    let done = committed(attach("a", &first));

    // The project has it, so the inbox may be empty. The name is still checked, and so is a file that has it.
    let again = attachment(&works[1], &digest);
    for name in ["../a.pdf", "/a.pdf", ".a.pdf", "a.txt"] {
        refused(&again.replace("a.pdf", name), "PDF is not in the inbox");
    }
    fs::write(inbox.join("a.pdf"), paper("two")).unwrap();
    refused(&again, "PDF in the inbox has changed");
    fs::write(inbox.join("a.pdf"), "text").unwrap();
    refused(&again, "not a PDF");
    fs::remove_file(inbox.join("a.pdf")).unwrap();
    // A size on record that is not that of the file is never kept.
    let size = data.len();
    t.raw("UPDATE document SET size=size+1");
    refused(&again, "stored PDF is missing or damaged");
    t.raw(&format!("UPDATE document SET size={size}"));
    committed(attach("b", &again));

    // An import may have stored something larger than any PDF accepted here.
    let huge = fs::File::create(&saved).unwrap();
    huge.set_len((64 << 20) + 1).unwrap();
    let third = attachment(&works[2], &digest);
    refused(&third, "PDF is too large");
    fs::write(&saved, &data).unwrap();

    // A linked directory is refused for every use, as it is by a backup.
    let part = || t.read(demo, Query::Pdf { uid: &done.uid, offset: 0 });
    assert!(part().is_ok() && t.read(None, Query::Doctor).is_ok());
    let moved = t.0.join("moved");
    fs::rename(&folder, &moved).unwrap();
    std::os::unix::fs::symlink(&moved, &folder).unwrap();
    assert_eq!(part(), Err("stored PDF is missing or damaged".into()));
    assert_eq!(t.read(None, Query::Doctor), Err("document missing or damaged".into()));
    refused(&third, "stored PDF is missing or damaged");
    fs::write(inbox.join("a.pdf"), &data).unwrap();
    refused(&third, "stored PDF is missing or damaged");
}
