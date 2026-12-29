//! RKB commands for any caller. Nothing here reads arguments, environment or standard streams, prints, or exits.
//! Each command runs on its own connection, which is closed and checked before the result is returned.
mod db;
mod nfc;
mod papers;
mod service;
#[cfg(test)]
mod tests;

use db::{literal as q, Db};
pub use db::{Error, Result};
pub use service::{Policy, Service};
use papers::Folders;
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::{
    fs,
    path::{Path, PathBuf},
};

/// The largest record accepted by a write, in bytes.
pub const MAX_INPUT: usize = 1_048_576;

/// The record revision that a write stored. `json` is the same as one JSON object, encoded by SQLite.
#[derive(Clone, Debug, PartialEq)]
pub struct Receipt {
    pub uid: String,
    pub revision: i64,
    pub json: String,
}

/// What is known about a write once its connection has ended.
#[derive(Clone, Debug, PartialEq)]
#[must_use]
pub enum Outcome {
    /// This call stored the write.
    Committed(Receipt),
    /// The store already holds exactly this write.
    Replayed(Receipt),
    /// This call stored nothing. An error with a `code` came from SQLite, such as a busy store: the same request
    /// may work later, and an earlier call may already have stored it.
    Rejected(Error),
    /// The write may or may not be stored, its receipt is damaged, or cleaning up failed. Only the same request and input are safe to retry.
    Unknown(Error),
}

pub struct Page {
    pub limit: usize,
    pub offset: usize,
}
impl Page {
    fn sql(&self) -> Result<String> {
        let limit = within(self.limit, 1, 200)?;
        Ok(format!("LIMIT {limit} OFFSET {}", within(self.offset, 0, 1_000_000)?))
    }
}
fn within(v: usize, min: usize, max: usize) -> Result<usize> {
    if v < min || v > max {
        return Err("number out of range".into());
    }
    Ok(v)
}

/// A command that changes nothing. Each result row is one JSON object.
pub enum Query<'a> {
    /// In a session opened for writing, this also proves that a write could start.
    Projects,
    Stats,
    Doctor,
    Search {
        project: &'a str,
        phrase: &'a str,
        kind: Option<&'a str>,
        page: Page,
    },
    List {
        project: &'a str,
        kind: Option<&'a str>,
        page: Page,
    },
    /// The current revision unless one is given.
    Show {
        uid: &'a str,
        revision: Option<usize>,
    },
    History {
        uid: &'a str,
    },
    Links {
        uid: &'a str,
        page: Page,
    },
    /// The works of a project as a bibliography, or those that match a UID, DOI, citation key or phrase. Each lists some
    /// of its PDFs, from the given one onward, and says how many it has.
    Bib {
        project: &'a str,
        find: Option<&'a str>,
        page: Page,
        pdfs: usize,
    },
    /// The same works for an export: without PDFs, but with the state of the whole bibliography. Pages with one state
    /// fit together.
    Entries {
        project: &'a str,
        find: Option<&'a str>,
        page: Page,
    },
    /// The PDFs that the operator left for the session's own project. Only for a session that may write.
    Inbox {
        offset: usize,
    },
    /// The inbox that the operator named outside the store, or null. Only for a session that may write.
    Folder,
    /// Part of a record's document, from a byte onward, as hex.
    Pdf {
        uid: &'a str,
        offset: usize,
    },
}

/// What a write is for. Each stores one record revision in the same way, by the same rules.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Act {
    Write,
    /// The record is a bibliographic entry, and no other work may have the same.
    Cite,
    /// The record is a new note that attaches a PDF to a work.
    Attach,
}

/// Creates a store in a new directory.
pub fn create(dir: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .mode(0o700)
        .create(dir)
        .map_err(|_| "store requires a fresh directory under an existing parent")?;
    Db::open(&locate(dir)?, false, true)?.end()
}

/// What follows `store.db` in the names of the store's files.
const SUFFIXES: [&str; 4] = ["", "-wal", "-shm", "-journal"];

fn locate(dir: &Path) -> Result<PathBuf> {
    // Rebuilding from components drops a trailing slash, which would follow a link.
    if dir.components().collect::<PathBuf>().is_symlink() {
        return Err("linked store refused".into());
    }
    // An absolute path cannot be taken for an SQLite URI.
    let file = dir
        .canonicalize()
        .map_err(|_| "cannot open store")?
        .join("store.db");
    for suffix in SUFFIXES {
        let mut path = file.clone().into_os_string();
        path.push(suffix);
        if let Ok(m) = fs::symlink_metadata(path) {
            if !m.is_file() || m.nlink() > 1 {
                return Err("linked or special store file refused".into());
            }
        }
    }
    Ok(file)
}

// JSON may escape NUL and lone surrogates, which SQLite text cannot carry safely.
fn bad_escape(json: &str) -> bool {
    let hex = |i: usize| u16::from_str_radix(json.get(i..i + 4).unwrap_or(""), 16).unwrap_or(0);
    let mut i = 0;
    while let Some(at) = json[i..].find('\\') {
        i += at;
        if json.as_bytes().get(i + 1) != Some(&b'u') {
            i += 2;
            continue;
        }
        i += 6;
        match hex(i - 4) {
            0 | 0xDC00..=0xDFFF => return true,
            0xD800..=0xDBFF => {
                let pair = json.get(i..i + 2) == Some("\\u");
                if !pair || !(0xDC00..=0xDFFF).contains(&hex(i + 2)) {
                    return true;
                }
                i += 6;
            }
            _ => {}
        }
    }
    false
}
fn known(db: &Db, scope: Option<&str>) -> Result<()> {
    if let Some(p) = scope {
        let found = format!("SELECT EXISTS (SELECT 1 FROM project WHERE slug={})", q(p));
        if db.one(&found)? != "1" {
            return Err("unknown project".into());
        }
    }
    Ok(())
}

fn valid_request(request: &str, scoped: bool) -> Result<()> {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"._:-".contains(&b);
    if request.is_empty() || request.len() > 128 || (scoped && !request.bytes().all(plain)) {
        return Err("invalid request id".into());
    }
    Ok(())
}

/// A write's identity as SQL: its typed request ID, the projects it may belong to, and its exact trimmed input.
struct Key {
    request: String,
    owner: String,
    payload: String,
}
impl Key {
    fn new(request: &str, scope: Option<&str>, input: &str) -> Self {
        // A scoped request ID is stored as a BLOB naming its project. SQLite never equates that with the
        // TEXT of an unscoped ID, so neither kind can meet the other or another project's.
        let (request, owner) = match scope {
            Some(p) => (
                format!("CAST({} AS BLOB)", q(&format!("{}:{p}{request}", p.len()))),
                format!("project={}", q(p)),
            ),
            None => (q(request), "1".into()),
        };
        let payload = q(input.trim());
        Key { request, owner, payload }
    }
    fn receipt(&self, db: &Db) -> Result<Receipt> {
        let Key { request, owner, .. } = self;
        let from = format!("FROM receipt t JOIN record r ON r.id=t.id JOIN revision v ON v.id=t.id AND v.n=t.n AND v.n<=r.head
            WHERE t.request={request} AND {owner}");
        // The UID travels as hex, because a row ends at the first NUL.
        let rows = db.query(&format!(
            "SELECT hex(uid) {from}; SELECT t.n {from}; SELECT json_object('uid',uid,'revision',t.n) {from}"
        ))?;
        let [uid, n, json] = rows.as_slice() else {
            return Err("receipt without its revision".into());
        };
        let uid = (0..uid.len()).step_by(2).map(|i| u8::from_str_radix(&uid[i..i + 2], 16));
        let uid = uid.collect::<std::result::Result<Vec<_>, _>>().map_err(|_| "invalid receipt")?;
        Ok(Receipt {
            uid: String::from_utf8(uid).map_err(|_| "invalid receipt")?,
            revision: n.parse().map_err(|_| "invalid receipt")?,
            json: json.clone(),
        })
    }
    /// The result this request already has, if any. The inner error means that its receipt exists but is damaged.
    fn stored(&self, db: &Db, act: Act) -> Result<Option<Result<Receipt>>> {
        const REUSED: &str = "request id reused with different data";
        let Key { request, payload, .. } = self;
        let same = db.query(&format!("SELECT payload={payload} FROM receipt WHERE request={request}"))?;
        match same.first().map(String::as_str) {
            None => Ok(None),
            Some("1") => {
                let receipt = self.receipt(db);
                // A plain write may have stored the same record, without the PDF.
                if let (Act::Attach, Ok(r)) = (act, &receipt) {
                    if !papers::attached(db, &r.uid)? {
                        return Err(REUSED.into());
                    }
                }
                Ok(Some(receipt))
            }
            Some(_) => Err(REUSED.into()),
        }
    }
}

/// Does everything but COMMIT, in a transaction left open. Gives the outcome instead if there is nothing to commit.
fn prepare(
    db: &Db,
    key: &Key,
    scope: Option<&str>,
    input: &str,
    special: (Act, Folders),
) -> std::result::Result<Receipt, Outcome> {
    db.query("BEGIN IMMEDIATE")
        .and_then(|_| known(db, scope))
        .map_err(Outcome::Rejected)?;
    match key.stored(db, special.0) {
        Ok(None) => add(db, key, scope, input, special).map_err(Outcome::Rejected),
        Ok(Some(Ok(receipt))) => Err(Outcome::Replayed(receipt)),
        Err(e) if e.code.is_none() => Err(Outcome::Rejected(e)),
        // An earlier call may have stored this write.
        Ok(Some(Err(e))) | Err(e) => Err(Outcome::Unknown(e)),
    }
}
/// Adds the record or revision, its links and its receipt.
fn add(db: &Db, key: &Key, scope: Option<&str>, input: &str, (act, at): (Act, Folders)) -> Result<Receipt> {
    let Key { request, payload, .. } = key;
    db.query(&format!(
        "CREATE TEMP TABLE input AS SELECT {payload} AS j, char(9,10,11,12,13,32) AS ws;"
    ))?;
    if db.one("SELECT json_valid(j) FROM input")? != "1" || bad_escape(input.trim()) {
        return Err("invalid JSON".into());
    }
    if let Some(p) = scope {
        if db.one("SELECT json_type(j,'$.project') IS NULL FROM input")? != "1" {
            return Err("invalid record".into());
        }
        db.query(&format!(
            "UPDATE input SET j=json_set(j,'$.project',{})",
            q(p)
        ))?;
    }
    let valid=db.one("SELECT coalesce(
      json_type(j)='object' AND json_type(j,'$.project')='text' AND length(j->>'project') BETWEEN 1 AND 100
      AND j->>'project'=trim(j->>'project',ws) AND j->>'project' NOT GLOB '*['||char(1)||'-'||char(31)||']*'
      AND json_type(j,'$.title')='text' AND length(trim(j->>'title',ws))>0
      AND (j->>'kind') IN ('work','question','note','passage','claim','check','handoff','attempt')
      AND json_type(j,'$.text')='text' AND length(trim(j->>'text',ws))>0
      AND coalesce(json_type(j,'$.body'),'object')='object'
      AND coalesce(json_type(j,'$.pins'),'array')='array'
      AND ( (json_type(j,'$.uid') IS NULL AND json_type(j,'$.expected') IS NULL)
       OR (json_type(j,'$.uid')='text' AND json_type(j,'$.expected')='integer'))
      AND NOT EXISTS (SELECT 1 FROM json_each(j) WHERE key NOT IN ('uid','expected','project','kind','title','text','body','pins'))
      AND NOT EXISTS (SELECT 1 FROM json_tree(j) GROUP BY parent,key HAVING count(*)>1)
      AND NOT EXISTS (SELECT 1 FROM json_each(j,'$.pins') p WHERE p.type!='object'
       OR json_type(p.value,'$.uid') IS NOT 'text' OR json_type(p.value,'$.rel') IS NOT 'text'
       OR json_type(p.value,'$.revision') IS NOT 'integer' OR (SELECT count(*) FROM json_each(p.value))!=3)
      ,0) FROM input")?;
    if valid != "1" {
        return Err("invalid record".into());
    }
    let exists = db.one("SELECT json_type(j,'$.uid') IS NOT NULL FROM input")? == "1";
    if exists {
        db.query("UPDATE record SET head=head+1 WHERE origin='local' AND EXISTS
        (SELECT 1 FROM input WHERE uid=j->>'uid' AND head=j->>'expected' AND project=j->>'project' AND kind=j->>'kind')")?;
        if db.one("SELECT changes()")? != "1" {
            return Err("CONFLICT: stale revision, imported record or unknown id".into());
        }
    } else {
        db.query("INSERT OR IGNORE INTO project SELECT j->>'project',j->>'project' FROM input;
          INSERT INTO record(project,kind,origin) SELECT j->>'project',j->>'kind','local' FROM input;
          UPDATE input SET j=json_set(j,'$.uid',(SELECT uid FROM record WHERE id=last_insert_rowid()))")?;
    }
    db.query("INSERT INTO revision SELECT id,head,j->>'title',j->>'text',coalesce(j->'body','{}'),strftime('%Y-%m-%dT%H:%M:%fZ','now')
       FROM record,input WHERE uid=j->>'uid';
       CREATE TEMP VIEW pins AS SELECT s.id src,s.head sn,s.kind k,d.id dst,d.head dn,d.kind dk,
          p.value->>'rel' rel,p.value->>'revision' expected
       FROM input JOIN record s ON s.uid=j->>'uid' JOIN json_each(j,'$.pins') p
       LEFT JOIN record d ON d.uid=p.value->>'uid' AND d.project=s.project;")?;
    if db.one(
        "SELECT count(*) FROM pins WHERE dst IS NULL OR dn!=expected OR src=dst
      OR NOT (rel='context' OR (rel='basis' AND k='claim' AND dk IN ('work','passage','claim'))
      OR (rel='checks' AND k='check' AND dk IN ('claim','passage','work'))
      OR (rel='quotes' AND k='passage' AND dk='work'))
      OR EXISTS (SELECT 1 FROM pins GROUP BY rel,dst HAVING count(*)>1)",
    )? != "0"
    {
        return Err("invalid or stale pin".into());
    }
    if db.one("SELECT CASE j->>'kind' WHEN 'check' THEN (SELECT count(*) FROM pins WHERE rel='checks')=1
      AND coalesce(j->>'body' IS NOT NULL AND (j->>'$.body.outcome') IN ('pass','fail','cannot_assess'),0)
      WHEN 'passage' THEN (SELECT count(*) FROM pins WHERE rel='quotes')=1 AND json_type(j,'$.body.locator') IS 'text'
       AND length(trim(j->>'$.body.locator',ws))>0
      WHEN 'claim' THEN (SELECT count(*) FROM pins WHERE rel='basis')>0 ELSE 1 END FROM input")?!="1"{
        return Err("missing basis, check outcome or passage locator".into());
    }
    db.query("INSERT INTO edge(src,sn,rel,dst,dn) SELECT src,sn,rel,dst,dn FROM pins")?;
    match act {
        Act::Write => papers::guard(db)?,
        Act::Cite => papers::cite(db)?,
        Act::Attach => papers::attach(db, at)?,
    }
    db.query(&format!("INSERT INTO receipt SELECT {request},{payload},id,head FROM record,input WHERE uid=j->>'uid';"))?;
    // Read before COMMIT, so that no later failure can hide a stored write.
    key.receipt(db)
}
fn commit(db: &Db) -> Result<()> {
    db.query("COMMIT").map(drop)
}
/// Ends the connection. An outcome counts only if that is confirmed.
fn finish(db: Db, outcome: Outcome) -> Outcome {
    match db.end() {
        Ok(()) => outcome,
        Err(e) => Outcome::Unknown(e),
    }
}
/// Finds out, in one snapshot on a new connection, whether the write is stored although COMMIT failed.
fn recover(file: &Path, key: &Key, act: Act, failure: Error) -> Outcome {
    // The store's files may have changed since the session opened, so check them again.
    let dir = file.parent().unwrap_or(file);
    let db = match locate(dir).and_then(|file| Db::open(&file, false, false)) {
        Ok(db) => db,
        Err(e) => return Outcome::Unknown(e),
    };
    let outcome = match db.query("BEGIN").and_then(|_| key.stored(&db, act)) {
        Ok(Some(Ok(receipt))) => Outcome::Replayed(receipt),
        Ok(None) => Outcome::Rejected(failure),
        Ok(Some(Err(e))) | Err(e) => Outcome::Unknown(e),
    };
    finish(db, outcome)
}

/// One connection to a store, for one command, limited to one project if `scope` names it.
pub struct Session {
    db: Db,
    file: PathBuf,
    scope: Option<String>,
    write: bool,
    act: Act,
    inbox: Option<PathBuf>,
}
impl Session {
    pub fn open(dir: &Path, scope: Option<&str>, write: bool) -> Result<Self> {
        let file = locate(dir)?;
        let db = Db::open(&file, write, false)?;
        known(&db, scope)?;
        Ok(Session {
            db,
            file,
            scope: scope.map(String::from),
            write,
            act: Act::Write,
            inbox: None,
        })
    }

    /// Takes PDFs from this directory, if one is given, instead of the inbox in the store.
    fn receiving(mut self, inbox: Option<PathBuf>) -> Self {
        self.inbox = inbox;
        self
    }

    /// Makes the write of this session one of another kind.
    pub fn acting(mut self, act: Act) -> Self {
        self.act = act;
        self
    }

    /// Checks a request ID, so that a caller can refuse it before reading the input.
    pub fn check_request(&self, request: &str) -> Result<()> {
        valid_request(request, self.scope.is_some())
    }

    /// Stores one JSON record, or returns the result it already has under this request ID.
    pub fn write(self, request: &str, input: &str) -> Outcome {
        self.write_with(request, input, commit)
    }

    // Tests pass another `commit` to reach failures that a healthy disk does not produce.
    fn write_with(
        self,
        request: &str,
        input: &str,
        commit: impl FnOnce(&Db) -> Result<()>,
    ) -> Outcome {
        self.write_if(request, input, || Ok(()), commit)
    }

    /// Asks `allow` once only COMMIT is left to do. If it refuses, the write is rolled back.
    fn write_if(
        self,
        request: &str,
        input: &str,
        allow: impl FnOnce() -> Result<()>,
        commit: impl FnOnce(&Db) -> Result<()>,
    ) -> Outcome {
        // Nothing is built from the request until it has passed.
        let allowed: Result<()> = if !self.write {
            Err("session is read-only".into())
        } else if let Err(e) = self.check_request(request) {
            Err(e)
        } else if input.len() > MAX_INPUT {
            Err("input too large".into())
        } else {
            Ok(())
        };
        let Session {
            db, file, scope, act, inbox, ..
        } = self;
        if let Err(e) = allowed {
            return finish(db, Outcome::Rejected(e));
        }
        let scope = scope.as_deref();
        let key = Key::new(request, scope, input);
        let at = Folders { store: file.parent().unwrap_or(&file), inbox: inbox.as_deref() };
        let receipt = match prepare(&db, &key, scope, input, (act, at)) {
            Ok(receipt) => receipt,
            Err(outcome) => return finish(db, outcome),
        };
        if let Err(e) = allow() {
            return finish(db, Outcome::Rejected(e));
        }
        match commit(&db) {
            Ok(()) if db.idle() => finish(db, Outcome::Committed(receipt)),
            Ok(()) => finish(db, Outcome::Unknown("transaction still open after commit".into())),
            // Only a busy store (5) or a broken constraint (19) leaves the store itself in no doubt.
            Err(e) if matches!(e.code, Some(5 | 19)) => match db.end() {
                Ok(()) => recover(&file, &key, act, e),
                Err(e) => Outcome::Unknown(e),
            },
            Err(e) => finish(db, Outcome::Unknown(e)),
        }
    }

    pub fn read(self, query: Query) -> Result<Vec<String>> {
        let rows = self.rows(query);
        self.db.end()?;
        rows
    }

    /// The same, but fails instead of collecting more than `most` bytes, counting one extra for each row.
    fn read_within(mut self, query: Query, most: usize) -> Result<Vec<String>> {
        self.db.limit(most);
        self.read(query)
    }

    fn dir(&self) -> &Path {
        self.file.parent().unwrap_or(&self.file)
    }

    // May leave a transaction open.
    fn rows(&self, query: Query) -> Result<Vec<String>> {
        let db = &self.db;
        // Filters rows to the scoped project, if any, before paging.
        let only = |column: &str| match &self.scope {
            Some(p) => format!("{column}={}", q(p)),
            None => "1".into(),
        };
        let of_kind = |kind: Option<&str>| match kind {
            Some(k) => format!("AND c.kind={}", q(k)),
            None => String::new(),
        };
        let revisions = |uid: &str, filter: &str| {
            db.query(&format!("SELECT json_object('project',project,'uid',uid,'revision',n,'kind',kind,'origin',origin,
            'title',title,'text',text,'body',json(body),'created',created,'document',digest) FROM record JOIN revision USING(id)
            LEFT JOIN attachment USING(id) WHERE uid={} AND {} {filter} ORDER BY n DESC",q(uid),only("project")))
        };
        let current = |project: &str, [snip, join, filter, clause, order, page]: [&str; 6]| {
            db.query(&format!("SELECT json_object('uid',c.uid,'revision',c.head,'kind',c.kind,'origin',c.origin,
             'title',c.title,'snippet',{snip}) FROM current c {join} WHERE c.project={} AND {} {filter} {clause}
             ORDER BY {order} {page}",q(project),only("c.project")))
        };
        match query {
            Query::Projects => {
                // This proves, without changing anything, that a write could start. On read-only files
                // SQLite lets BEGIN IMMEDIATE pass and refuses only a statement that writes.
                let access = if self.write {
                    db.query("BEGIN IMMEDIATE; UPDATE project SET title=title WHERE 0")?;
                    ",'access','write'"
                } else {
                    ""
                };
                db.query(&format!("SELECT json_object('project',slug,'title',title{access}) FROM project WHERE {} ORDER BY slug",only("slug")))
            }
            Query::Stats => db.query(&format!("SELECT json_object('project',project,'origin',origin,'kind',kind,'count',count(*)) FROM record WHERE {} GROUP BY project,origin,kind ORDER BY 1",only("project"))),
            Query::Doctor => {
                if self.scope.is_some() {
                    return Err("command not available with --project".into());
                }
                // One transaction, so every check sees the same snapshot.
                db.query("BEGIN")?;
            if db.query("PRAGMA integrity_check")?!=["ok"] || db.one("SELECT count(*) FROM pragma_foreign_key_check")?!="0"
               || db.one("SELECT count(*) FROM record r WHERE head!=(SELECT count(*) FROM revision v WHERE v.id=r.id)
                  OR head!=(SELECT max(n) FROM revision v WHERE v.id=r.id) OR (origin!='local' AND head!=1)")?!="0"
               || db.one("SELECT count(*) FROM edge JOIN record s ON s.id=src JOIN record d ON d.id=dst WHERE s.project!=d.project")?!="0"
               || db.one("SELECT count(*) FROM current c LEFT JOIN search s ON c.id=s.rowid WHERE s.title IS NOT c.title OR s.text IS NOT c.text")?!="0"
               || db.one("SELECT (SELECT count(*) FROM search)=(SELECT count(*) FROM record)")?!="1" {
                return Err("integrity failure".into());
            }
            if !papers::intact(db, self.dir())? {
                return Err("document missing or damaged".into());
            }
            db.query("SELECT json_object('integrity','ok','records',(SELECT count(*) FROM record),'edges',(SELECT count(*) FROM edge),'documents',(SELECT count(*) FROM document))")
            }
            Query::Show { uid, revision: None } => revisions(uid, "AND n=head"),
            Query::Show { uid, revision: Some(n) } => {
                revisions(uid, &format!("AND n={}", within(n, 1, i32::MAX as usize)?))
            }
            Query::History { uid } => revisions(uid, ""),
            Query::Links { uid, page } => {
                let uid = q(uid);
                db.query(&format!("SELECT json_object('direction',CASE WHEN src=r.id THEN 'out' ELSE 'in' END,
            'relation',rel,'detail',json(detail),'uid',other.uid,'kind',other.kind,'title',v.title,'revision',v.n,
            'own_revision',CASE WHEN src=r.id THEN sn ELSE dn END,'stale',sn!=s.head OR dn!=d.head)
            FROM record r JOIN edge ON (src=r.id OR dst=r.id) JOIN record s ON s.id=src JOIN record d ON d.id=dst
            JOIN record other ON other.id=CASE WHEN src=r.id THEN dst ELSE src END
            JOIN revision v ON v.id=other.id AND v.n=CASE WHEN src=r.id THEN dn ELSE sn END
            WHERE r.uid={uid} AND {} AND s.project=d.project AND (src!=r.id OR sn=r.head) ORDER BY rel,other.uid,sn,dn,detail,src=r.id {}",only("r.project"),page.sql()?))
            }
            Query::Search { project, phrase, kind, page } => {
                if phrase.trim().is_empty() {
                    return Err("empty phrase".into());
                }
                let phrase = format!("\"{}\"", phrase.replace('"', "\"\""));
                current(project, [
                    "snippet(search,-1,'[',']','…',26)",
                    "JOIN search ON search.rowid=c.id AND search.title=c.title AND search.text=c.text",
                    &of_kind(kind),
                    &format!("AND search MATCH {}", q(&phrase)),
                    // Rank weighs words by every project's text, so a scoped search does not use it.
                    if self.scope.is_some() { "c.title,c.uid" } else { "rank,c.uid" },
                    &page.sql()?,
                ])
            }
            Query::List { project, kind, page } => current(project, [
                "substr(c.text,1,180)", "", &of_kind(kind), "", "c.title,c.uid", &page.sql()?,
            ]),
            Query::Bib { project, find, page, pdfs } => papers::bibliography(db, project, find, (&page, Some(pdfs)), &only("project")),
            Query::Entries { project, find, page } => papers::bibliography(db, project, find, (&page, None), &only("project")),
            Query::Inbox { offset } => match &self.scope {
                Some(slug) if self.write => {
                    let at = Folders { store: self.dir(), inbox: self.inbox.as_deref() };
                    papers::inbox(db, at, slug, within(offset, 0, 1_000_000)?)
                }
                _ => Err("the inbox needs a project that may be written".into()),
            },
            Query::Folder if self.write => {
                let folder = self.inbox.as_ref().and_then(|f| f.to_str()).map_or("NULL".into(), q);
                db.query(&format!("SELECT json_object('folder',{folder})"))
            }
            Query::Folder => Err("the inbox needs a project that may be written".into()),
            Query::Pdf { uid, offset } => papers::document(db, self.dir(), uid, &only("project"), offset),
        }
    }
}
