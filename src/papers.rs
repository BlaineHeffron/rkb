//! PDFs and bibliographic entries. Both are ordinary records: every rule about revisions, receipts and projects applies.
//!
//! - An entry is a work whose body has `csl`, a CSL-JSON item. Any other work can be described instead by a local note
//!   whose body has `csl` and whose only pin is a `context` to it. The work keeps its identity and stays as it is.
//! - A PDF is attached to a new note whose only pin is a `context` to its work. Its bytes are in `documents` beside the
//!   store, named after their digest.
use crate::{
    db::{literal as q, Db},
    Error, Page, Result,
};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Seek, SeekFrom, Write},
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::Path,
};

/// The largest PDF accepted, in bytes.
const MAX_PDF: u64 = 64 << 20;
/// The most bytes of a document in one answer. As hex they fit in one result of the queue.
const CHUNK: u64 = 512 << 10;
/// The most inbox files in one answer. Each is read whole.
const FILES: usize = 10;
const DAMAGED: &str = "stored PDF is missing or damaged";

const K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];
/// SHA-256 in lower-case hex.
pub fn sha256(data: &[u8]) -> String {
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let whole = data.len() / 64 * 64;
    let mut end = data[whole..].to_vec();
    end.push(0x80);
    end.resize((end.len() + 8).next_multiple_of(64) - 8, 0);
    end.extend((data.len() as u64 * 8).to_be_bytes());
    for block in data[..whole].chunks_exact(64).chain(end.chunks_exact(64)) {
        let mut w = [0u32; 64];
        for (word, bytes) in w.iter_mut().zip(block.chunks_exact(4)) {
            *word = u32::from_be_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]);
        }
        for i in 16..64 {
            let (a, b) = (w[i - 15], w[i - 2]);
            let s0 = a.rotate_right(7) ^ a.rotate_right(18) ^ (a >> 3);
            let s1 = b.rotate_right(17) ^ b.rotate_right(19) ^ (b >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let mut v = h;
        for i in 0..64 {
            let [a, b, c, d, e, f, g, last] = v;
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let t1 = last.wrapping_add(s1).wrapping_add((e & f) ^ (!e & g));
            let t1 = t1.wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let t2 = s0.wrapping_add((a & b) ^ (a & c) ^ (b & c));
            v = [t1.wrapping_add(t2), a, b, c, d.wrapping_add(t1), e, f, g];
        }
        for (sum, x) in h.iter_mut().zip(v) {
            *sum = sum.wrapping_add(x);
        }
    }
    h.iter().map(|x| format!("{x:08x}")).collect()
}

/// Opens a regular file with one name, never through a link. Also gives its size.
fn open(path: &Path) -> Option<(File, u64)> {
    let seen = fs::symlink_metadata(path).ok()?;
    if !seen.is_file() || seen.nlink() != 1 {
        return None;
    }
    let file = File::open(path).ok()?;
    let m = file.metadata().ok()?;
    ((m.dev(), m.ino()) == (seen.dev(), seen.ino())).then_some((file, m.len()))
}
fn load(path: &Path) -> Option<Vec<u8>> {
    let (file, size) = open(path)?;
    let mut data = Vec::new();
    file.take(size + 1).read_to_end(&mut data).ok()?;
    (data.len() as u64 == size).then_some(data)
}
fn is_folder(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|m| m.is_dir())
}

/// Why these bytes are not taken for a whole PDF, if so. This checks the frame of the file, not its pages.
fn problem(data: &[u8]) -> Option<&'static str> {
    let has = |part: &[u8], mark: &[u8]| part.windows(mark.len()).any(|w| w == mark);
    let (start, end) = (&data[..data.len().min(1024)], &data[data.len().saturating_sub(2048)..]);
    if !has(start, b"%PDF-") {
        Some("not a PDF")
    } else if !has(end, b"startxref") || !has(end, b"%%EOF") {
        Some("incomplete PDF")
    } else {
        None
    }
}
/// Reads a PDF from the operator's inbox for one project. The name can only be that of a file directly in it.
fn receive(dir: &Path, slug: &str, name: &str) -> Result<Vec<u8>> {
    let folder = dir.join("inbox").join(slug);
    if !plain(slug) || !is_pdf_name(name) || !is_folder(&dir.join("inbox")) || !is_folder(&folder) {
        return Err("PDF is not in the inbox".into());
    }
    let path = folder.join(name);
    if fs::symlink_metadata(&path).is_err() {
        return Err("PDF is not in the inbox".into());
    }
    let (_, size) = open(&path).ok_or("linked, special or unreadable file")?;
    if size > MAX_PDF {
        return Err("PDF is too large".into());
    }
    let data = load(&path).ok_or("linked, special or unreadable file")?;
    problem(&data).map_or(Ok(data), |why| Err(why.into()))
}
/// Whether a project's name can name its inbox.
fn plain(slug: &str) -> bool {
    let safe = |b: u8| b.is_ascii_alphanumeric() || b"._-".contains(&b);
    !slug.starts_with('.') && slug.bytes().all(safe)
}
fn is_pdf_name(name: &str) -> bool {
    let odd = |c: char| c == '/' || c.is_control();
    !name.starts_with('.') && !name.contains(odd) && name.to_ascii_lowercase().ends_with(".pdf")
}

/// The records that carry a PDF of the work with this row ID: the work itself, if imported so, and the notes for it.
fn carriers(work: &str) -> String {
    format!("SELECT {work} UNION ALL SELECT e.src FROM edge e JOIN record h ON h.id=e.src AND h.head=e.sn
      WHERE e.dst={work} AND e.rel='context' AND h.kind='note' AND h.origin='local'")
}

/// What waits in the inbox of a project, ten files at a time.
pub fn inbox(db: &Db, dir: &Path, slug: &str, offset: usize) -> Result<Vec<String>> {
    let folder = dir.join("inbox").join(slug);
    if !plain(slug) || !is_folder(&dir.join("inbox")) || !is_folder(&folder) {
        return Ok(Vec::new());
    }
    let entries = fs::read_dir(&folder).map_err(|_| "cannot read the inbox")?;
    let names = entries.filter_map(|e| e.ok()?.file_name().into_string().ok());
    let mut names: Vec<_> = names.filter(|n| is_pdf_name(n)).collect();
    names.sort();
    let mut rows = Vec::new();
    for name in names.iter().skip(offset).take(FILES) {
        let (size, digest, why) = match receive(dir, slug, name) {
            Ok(data) => (data.len().to_string(), q(&sha256(&data)), "NULL".into()),
            Err(e) => ("NULL".into(), "NULL".into(), q(&e.text)),
        };
        rows.push(db.one(&format!(
            "SELECT json_object('name',{},'size',{size},'sha256',{digest},'problem',{why},'works',json((
               SELECT json_group_array(uid) FROM (SELECT w.uid FROM record w WHERE w.project={} AND w.kind='work' AND EXISTS
                 (SELECT 1 FROM attachment a WHERE a.digest={digest} AND a.id IN ({})) ORDER BY w.uid))))",
            q(name), q(slug), carriers("w.id")
        ))?);
    }
    Ok(rows)
}

/// Part of one document, or nothing if this record has none. The reader checks the digest of the whole.
pub fn document(db: &Db, dir: &Path, uid: &str, only: &str, offset: usize) -> Result<Vec<String>> {
    let found = db.query(&format!(
        "SELECT digest||' '||size FROM record JOIN attachment USING(id) JOIN document USING(digest) WHERE uid={} AND {only}",
        q(uid)
    ))?;
    let Some((digest, size)) = found.first().and_then(|row| row.split_once(' ')) else {
        return Ok(Vec::new());
    };
    let (mut file, length) = open(&dir.join("documents").join(digest)).ok_or(DAMAGED)?;
    if length.to_string() != size {
        return Err(DAMAGED.into());
    }
    let offset = offset as u64;
    if offset > length {
        return Err("number out of range".into());
    }
    let wanted = CHUNK.min(length - offset);
    let mut data = Vec::new();
    let read = file.seek(SeekFrom::Start(offset)).and_then(|_| file.take(wanted).read_to_end(&mut data));
    if read.is_err() || data.len() as u64 != wanted {
        return Err(DAMAGED.into());
    }
    let hex: String = data.iter().map(|b| format!("{b:02x}")).collect();
    Ok(vec![format!(r#"{{"sha256":"{digest}","size":{size},"offset":{offset},"data":"{hex}"}}"#)])
}

/// Whether every listed document is there, whole and unchanged.
pub fn intact(db: &Db, dir: &Path) -> Result<bool> {
    let listed = db.query("SELECT digest||' '||size FROM document")?;
    Ok(listed.iter().all(|row| {
        let (digest, size) = row.split_once(' ').unwrap_or_default();
        let data = load(&dir.join("documents").join(digest));
        data.is_some_and(|d| d.len().to_string() == size && sha256(&d) == digest)
    }))
}

/// Puts a document in place in one step, already on disk under its final name.
fn place(folder: &Path, digest: &str, data: &[u8]) -> io::Result<()> {
    let part = folder.join(format!("part-{digest}"));
    match fs::remove_file(&part) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
        _ => {} // an interrupted attempt may have left one
    }
    let mut file = OpenOptions::new().write(true).create_new(true).mode(0o600).open(&part)?;
    let done = file.write_all(data).and_then(|_| file.sync_all());
    let done = done.and_then(|_| fs::rename(&part, folder.join(digest)));
    if done.is_err() {
        let _ = fs::remove_file(&part);
    }
    done?;
    File::open(folder)?.sync_all()
}

/// Attaches the PDF that the new record in `input` names. The file is stored before COMMIT, so a failure can only leave an
/// unlisted file, which a retry uses.
pub fn attach(db: &Db, dir: &Path) -> Result<()> {
    let valid = db.one(
        "SELECT coalesce(j->>'kind'='note' AND json_type(j,'$.expected') IS NULL
      AND (SELECT count(*) FROM json_each(j,'$.body'))=1 AND json_type(j,'$.body.pdf')='object'
      AND (SELECT count(*) FROM json_each(j,'$.body.pdf'))=2 AND json_type(j,'$.body.pdf.name')='text'
      AND json_type(j,'$.body.pdf.sha256')='text' AND length(j->>'$.body.pdf.sha256')=64
      AND (j->>'$.body.pdf.sha256') NOT GLOB '*[^0-9a-f]*'
      AND (SELECT count(*)=1 AND min(rel='context' AND dk='work') FROM pins),0) FROM input",
    )?;
    if valid != "1" {
        return Err("invalid attachment".into());
    }
    let slug = db.one("SELECT j->>'project' FROM input")?;
    let name = db.one("SELECT j->>'$.body.pdf.name' FROM input")?;
    let digest = db.one("SELECT j->>'$.body.pdf.sha256' FROM input")?;
    let known = |ids: &str| db.one(&format!("SELECT EXISTS (SELECT 1 FROM attachment WHERE digest='{digest}' AND id IN ({ids}))"));
    if known(&carriers("(SELECT dst FROM pins)"))? == "1" {
        return Err("PDF is already attached to this work".into());
    }
    // Nothing may tell that another project has this document.
    let received = if known(&format!("SELECT id FROM record WHERE project={}", q(&slug)))? == "1" {
        None
    } else {
        let data = receive(dir, &slug, &name)?;
        if sha256(&data) != digest {
            return Err("PDF in the inbox has changed".into());
        }
        Some(data)
    };
    let folder = dir.join("documents");
    let saved = folder.join(&digest);
    let size = match received {
        Some(data) if fs::symlink_metadata(&saved).is_err() => {
            let made = fs::DirBuilder::new().mode(0o700).create(&folder);
            let made = made.and_then(|_| File::open(dir)?.sync_all());
            if (made.is_err() && !is_folder(&folder)) || place(&folder, &digest, &data).is_err() {
                return Err("cannot store the PDF".into());
            }
            data.len()
        }
        _ => {
            let data = load(&saved).filter(|d| sha256(d) == digest).ok_or(DAMAGED)?;
            if let Some(why) = problem(&data) {
                return Err(why.into());
            }
            data.len()
        }
    };
    db.query(&format!(
        "INSERT OR IGNORE INTO document VALUES('{digest}',{size});
         INSERT INTO attachment SELECT id,'{digest}' FROM record,input WHERE uid=j->>'uid'"
    ))?;
    Ok(())
}
/// Whether the record of a receipt has the PDF that it should have.
pub fn attached(db: &Db, uid: &str) -> Result<bool> {
    let found = format!("SELECT EXISTS (SELECT 1 FROM attachment JOIN record USING(id) WHERE uid={})", q(uid));
    Ok(db.one(&found)? == "1")
}

/// A DOI without what precedes it in a link, in lower case, or NULL.
fn doi(x: &str) -> String {
    format!("CASE WHEN instr({x},'10.')>0 THEN lower(trim(substr({x},instr({x},'10.')))) END")
}
/// The notes that describe the work with this row ID.
fn describing(work: &str) -> String {
    format!("SELECT n.id FROM edge e JOIN current n ON n.id=e.src AND n.head=e.sn WHERE e.dst={work} AND e.rel='context'
      AND n.kind='note' AND n.origin='local' AND json_type(n.body,'$.csl') IS 'object'")
}
/// Every work of a project with what describes it: its own `csl`, a note, or only what an import happens to have.
/// `suid` is the record to revise, if one can be.
fn entries(project: &str) -> String {
    let own = "json_type(w.body,'$.csl') IS 'object'";
    format!("SELECT w.id,w.uid,w.head,w.origin,w.title,s.id sid,CASE s.origin WHEN 'local' THEN s.uid END suid,s.head shead,
      coalesce(s.body->'csl',json_patch('{{}}',json_object('title',w.title,'DOI',coalesce(w.body->>'DOI',w.body->>'doi'),
        'URL',coalesce(w.body->>'URL',w.body->>'url')))) csl, coalesce(s.body->'distinct_from','[]') apart
      FROM current w LEFT JOIN current s ON s.id=CASE WHEN {own} AND w.origin='local' THEN w.id
        ELSE coalesce((SELECT min(id) FROM ({})),CASE WHEN {own} THEN w.id END) END
      WHERE w.kind='work' AND w.project={}", describing("w.id"), q(project))
}

/// The works of a project as a bibliography. `find` is a UID, a DOI, a citation key or a phrase.
pub fn bibliography(db: &Db, project: &str, find: Option<&str>, page: &Page, only: &str) -> Result<Vec<String>> {
    let chosen = match find {
        None => "1".into(),
        Some(f) if f.trim().is_empty() => return Err("empty phrase".into()),
        Some(f) => {
            let phrase = q(&format!("\"{}\"", f.replace('"', "\"\"")));
            let found = format!("(SELECT rowid FROM search WHERE search MATCH {phrase})");
            let f = q(f.trim());
            format!("(uid={f} OR csl->>'citation-key'={f} OR {}={} OR id IN {found} OR sid IN {found})",
                doi("(csl->>'DOI')"), doi(&f))
        }
    };
    db.query(&format!("SELECT json_object('uid',uid,'revision',head,'origin',origin,
      'entry',json(CASE WHEN suid IS NOT NULL THEN json_object('uid',suid,'revision',shead) END),'csl',json(csl),
      'pdfs',json((SELECT json_group_array(json_object('uid',uid,'title',title,'sha256',digest,'size',size)) FROM
        (SELECT p.uid,p.title,d.digest,d.size FROM attachment a JOIN document d USING(digest) JOIN current p ON p.id=a.id
         WHERE a.id IN ({}) ORDER BY p.uid)))) FROM (SELECT *,{} project FROM ({})) w WHERE {chosen} AND {only} ORDER BY title,uid {}",
      carriers("w.id"), q(project), entries(project), page.sql()?))
}

/// What makes two entries the same work.
struct Entry {
    uid: String,
    doi: String,
    key: String,
    year: String,
    apart: String,
    title: String,
}
impl Entry {
    fn all(db: &Db, project: &str) -> Result<Vec<Self>> {
        let line = |x: &str| format!("replace(coalesce({x},''),char(10),' ')");
        let rows = db.query(&format!(
            "SELECT uid||char(10)||{}||char(10)||{}||char(10)||{}||char(10)||{}||char(10)||{} FROM ({})",
            line(&doi("(csl->>'DOI')")), line("csl->>'citation-key'"), line(r#"csl->>'$.issued."date-parts"[0][0]'"#),
            line("apart"), line("csl->>'title'"), entries(project)
        ))?;
        Ok(rows.iter().map(|row| {
            let mut parts = row.split('\n').map(String::from);
            let mut next = || parts.next().unwrap_or_default();
            let (uid, doi, key, year, apart) = (next(), next(), next().to_lowercase(), next(), next());
            let title = next().chars().filter(|c| c.is_alphanumeric()).flat_map(char::to_lowercase).collect();
            Entry { uid, doi, key, year, apart, title }
        }).collect())
    }
    /// Why these are taken for one work, the surest reason first.
    fn same(&self, other: &Self) -> Option<(u8, &'static str)> {
        let equal = |a: &str, b: &str| !a.is_empty() && a == b;
        let differ = |a: &str, b: &str| !a.is_empty() && !b.is_empty() && a != b;
        let apart = self.apart.contains(&other.uid) || other.apart.contains(&self.uid);
        if equal(&self.doi, &other.doi) {
            Some((0, "DOI"))
        } else if equal(&self.key, &other.key) {
            Some((1, "citation key"))
        } else if !apart && equal(&self.title, &other.title)
            && !differ(&self.doi, &other.doi) && !differ(&self.year, &other.year)
        {
            Some((2, "title"))
        } else {
            None
        }
    }
}
/// Holds the record in `input`, already added, to the rules for an entry, and refuses a second one for the same work.
pub fn cite(db: &Db) -> Result<()> {
    let valid = db.one(&format!(
        "SELECT coalesce((j->>'kind') IN ('work','note') AND json_type(j,'$.body.csl')='object'
      AND NOT EXISTS (SELECT 1 FROM json_each(j,'$.body') WHERE key NOT IN ('csl','distinct_from'))
      AND coalesce(json_type(j,'$.body.distinct_from'),'array')='array'
      AND json_type(j,'$.body.csl.type')='text' AND json_type(j,'$.body.csl.title')='text'
      AND j->>'$.body.csl.title'=j->>'title'
      AND (json_type(j,'$.body.csl.DOI') IS NULL OR (json_type(j,'$.body.csl.DOI')='text'
        AND j->>'$.body.csl.DOI' GLOB '10.[0-9]*/?*' AND j->>'$.body.csl.DOI'={}))
      AND coalesce(json_type(j,'$.body.csl.\"citation-key\"'),'text')='text'
      AND (j->>'kind'='work' OR (SELECT count(*)=1 AND min(rel='context' AND dk='work') FROM pins)),0) FROM input",
        doi("(j->>'$.body.csl.DOI')")
    ))?;
    if valid != "1" {
        return Err("invalid entry".into());
    }
    let bare = "json_type(v.body,'$.csl') IS NOT 'object'";
    if db.one(&format!("SELECT count(*) FROM input JOIN record r ON r.uid=j->>'uid' JOIN revision v ON v.id=r.id AND v.n=r.head-1
        WHERE {bare}"))? != "0" {
        return Err("record is not an entry, describe the work with about".into());
    }
    let note = db.one("SELECT j->>'kind'='note' FROM input")? == "1";
    if note && db.one(&format!("SELECT (SELECT count(*) FROM ({}))=1 AND EXISTS (SELECT 1 FROM current v JOIN pins ON v.id=dst
        WHERE v.origin!='local' OR {bare})", describing("(SELECT dst FROM pins)")))? != "1" {
        return Err("work already has an entry, revise that".into());
    }
    let uid = db.one(if note { "SELECT uid FROM record JOIN pins ON id=dst" } else { "SELECT j->>'uid' FROM input" })?;
    let all = Entry::all(db, &db.one("SELECT j->>'project' FROM input")?)?;
    let mine = all.iter().find(|e| e.uid == uid).ok_or("invalid entry")?;
    let others = all.iter().filter(|e| e.uid != uid);
    match others.filter_map(|e| Some((mine.same(e)?, &e.uid))).min() {
        Some(((_, why), uid)) => Err(Error { code: None, text: format!("DUPLICATE {why}: {uid}") }),
        None => Ok(()),
    }
}
