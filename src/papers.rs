//! PDFs and bibliographic entries. Both are ordinary records: every rule about revisions, receipts and projects applies.
//!
//! - An entry is a work whose body has `csl`, a CSL-JSON item. Any other work can be described instead by a local note
//!   whose body has `csl` and whose only pin is a `context` to it. The work keeps its identity and stays as it is.
//! - A PDF is attached to a new note whose only pin is a `context` to its work. Its bytes are in `documents` beside the
//!   store, named after their digest.
use crate::{
    db::{literal as q, Db},
    nfc::nfc,
    within, Error, Page, Result,
};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Seek, SeekFrom, Write},
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

/// The largest PDF accepted, in bytes.
const MAX_PDF: u64 = 64 << 20;
/// The most bytes of a document in one answer. As hex they fit in one result of the queue.
const CHUNK: u64 = 512 << 10;
/// The most inbox files in one answer. Each is read whole.
const FILES: usize = 10;
/// The most PDFs, and characters of each title, that one work has in one answer, so that any work fits in one.
const PDFS: usize = 20;
const TITLE: usize = 200;
/// The most works named for one inbox file, so that ten files fit in one result of the queue.
const WORKS: usize = 1000;
const DAMAGED: &str = "stored PDF is missing or damaged";
const ABSENT: &str = "PDF is not in the inbox";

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
    digest(data).expect("memory can be read").0
}
/// SHA-256 of all that can be read, a part at a time, and its length.
fn digest(mut from: impl Read) -> io::Result<(String, u64)> {
    const PART: usize = 64 << 10;
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let (mut data, mut length, mut last) = (Vec::with_capacity(PART + 128), 0, false);
    while !last {
        data.clear();
        let count = from.by_ref().take(PART as u64).read_to_end(&mut data)?;
        length += count as u64;
        last = count < PART;
        if last {
            data.push(0x80);
            data.resize((data.len() + 8).next_multiple_of(64) - 8, 0);
            data.extend((length * 8).to_be_bytes());
        }
        data.chunks_exact(64).for_each(|block| mix(&mut h, block));
    }
    Ok((h.iter().map(|x| format!("{x:08x}")).collect(), length))
}
fn mix(h: &mut [u32; 8], block: &[u8]) {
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
    let mut v = *h;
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
/// Reads an opened file, whose size the caller has found acceptable.
fn whole((file, size): (File, u64)) -> Option<Vec<u8>> {
    let mut data = Vec::new();
    file.take(size + 1).read_to_end(&mut data).ok()?;
    (data.len() as u64 == size).then_some(data)
}
fn is_folder(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|m| m.is_dir())
}

fn find(data: &[u8], mark: &[u8]) -> Option<usize> {
    data.windows(mark.len()).position(|w| w == mark)
}
/// The number that starts these bytes, and what follows it.
fn number(data: &[u8]) -> Option<(usize, &[u8])> {
    let end = data.iter().position(|b| !b.is_ascii_digit()).unwrap_or(data.len());
    Some((std::str::from_utf8(&data[..end]).ok()?.parse().ok()?, &data[end..]))
}
/// Takes a cross-reference table: sections that each hold as many entries as they say, then the start of a trailer.
fn table(mut rest: &[u8]) -> Option<()> {
    let next = |data| number(<[u8]>::trim_ascii_start(data));
    loop {
        let mut count;
        (_, rest) = next(rest)?;
        (count, rest) = next(rest)?;
        while count > 0 {
            (_, rest) = next(rest)?;
            (_, rest) = next(rest)?;
            rest = rest.trim_ascii_start();
            rest = rest.strip_prefix(b"n").or(rest.strip_prefix(b"f"))?;
            count -= 1;
        }
        if let Some(trailer) = rest.trim_ascii_start().strip_prefix(b"trailer") {
            return trailer.trim_ascii_start().starts_with(b"<<").then_some(());
        }
    }
}
/// Takes the start of an object that is a cross-reference stream, by the type in its dictionary. What follows is not read.
fn stream(part: &[u8]) -> Option<()> {
    let (_, rest) = number(part)?;
    let (_, rest) = number(rest.trim_ascii_start())?;
    let object = rest.trim_ascii_start().strip_prefix(b"obj")?.trim_ascii();
    let dictionary = object[..find(object, b"stream")?].trim_ascii_end();
    let mut types = dictionary.windows(5).enumerate().filter(|(_, w)| w == b"/Type").map(|(at, _)| &dictionary[at + 5..]);
    let named = |after: &[u8]| {
        let end = after.trim_ascii_start().strip_prefix(b"/XRef")?.first()?;
        (end.is_ascii_whitespace() || b"/<>[(".contains(end)).then_some(())
    };
    (dictionary.starts_with(b"<<") && dictionary.ends_with(b">>")).then(|| types.find_map(named))?
}
/// Whether the file ends with the place of a cross-reference table or stream, and one begins there. `header` is where the
/// PDF begins: some files have other bytes first, which their own offsets may or may not count.
fn has_table(data: &[u8], header: usize) -> Option<bool> {
    let from = data.len().saturating_sub(2048).max(header);
    let last = |end: usize, mark: &[u8]| Some(from + data[from..end].windows(mark.len()).rposition(|w| w == mark)?);
    let end = last(data.len(), b"%%EOF")?;
    let start = last(end, b"startxref")?;
    let (offset, rest) = number(data[start + 9..end].trim_ascii_start())?;
    let body = &data[..start];
    let at = |place: usize| {
        let part = body.get(place..)?.trim_ascii_start();
        part.strip_prefix(b"xref").map_or_else(|| stream(part), table)
    };
    Some(rest.trim_ascii().is_empty() && offset > 0
        && (at(offset).is_some() || at(offset.checked_add(header)?).is_some()))
}
/// Why these bytes are not taken for a whole PDF, if so. This checks the frame of the file, not its pages.
fn problem(data: &[u8]) -> Option<&'static str> {
    let header = find(&data[..data.len().min(1024)], b"%PDF-").filter(|at| {
        matches!(data[at + 5..], [b'1'..=b'2', b'.', b'0'..=b'9', after, ..] if after.is_ascii_whitespace())
    });
    match header {
        None => Some("not a PDF"),
        Some(at) if has_table(data, at) != Some(true) => Some("incomplete or damaged PDF"),
        Some(_) => None,
    }
}
/// Reads a file that may be taken as a PDF. Size and content are those of one open file.
fn read_pdf(path: &Path, unreadable: &str) -> Result<Vec<u8>> {
    let file = open(path).ok_or(unreadable)?;
    if file.1 > MAX_PDF {
        return Err("PDF is too large".into());
    }
    let data = whole(file).ok_or(unreadable)?;
    problem(&data).map_or(Ok(data), |why| Err(why.into()))
}
/// Where a session finds files: its store and, if the operator named one, the inbox of its project outside the store.
#[derive(Clone, Copy)]
pub struct Folders<'a> {
    pub store: &'a Path,
    pub inbox: Option<&'a Path>,
}
/// Whether this is a real directory of this user that nobody else may write to, at a path without links.
pub fn is_own_folder(path: &Path) -> bool {
    path.canonicalize().is_ok_and(|real| real == path) && fs::symlink_metadata(path).is_ok_and(|m| m.is_dir() && m.uid() == crate::service::me() && m.mode() & 0o022 == 0)
}
/// Reads a PDF from the inbox for one project, or gives nothing if it is not there. The name can only be that of a file
/// directly in it.
fn receive(at: Folders, slug: &str, name: &str) -> Result<Option<Vec<u8>>> {
    if !is_pdf_name(name) {
        return Err(ABSENT.into());
    }
    let Some(path) = inbox_of(at, slug).map(|folder| folder.join(name)).filter(|p| fs::symlink_metadata(p).is_ok()) else {
        return Ok(None);
    };
    read_pdf(&path, "linked, special or unreadable file").map(Some)
}
/// The inbox of a project: the one that the operator named, or else the one in the store, if the project's name can name
/// one and there is one with exactly that name. Where a filesystem ignores case, another project may differ only in that.
fn inbox_of(at: Folders, slug: &str) -> Option<PathBuf> {
    if let Some(folder) = at.inbox {
        return is_own_folder(folder).then(|| folder.into());
    }
    let dir = at.store;
    let safe = |b: u8| b.is_ascii_alphanumeric() || b"._-".contains(&b);
    let (all, folder) = (dir.join("inbox"), dir.join("inbox").join(slug));
    let usable = !slug.starts_with('.') && slug.bytes().all(safe) && is_folder(&all) && is_folder(&folder);
    (usable && fs::read_dir(all).ok()?.any(|e| e.is_ok_and(|e| e.file_name() == slug))).then_some(folder)
}
fn is_pdf_name(name: &str) -> bool {
    let odd = |c: char| c == '/' || c.is_control();
    !name.starts_with('.') && !name.contains(odd) && name.to_ascii_lowercase().ends_with(".pdf")
}

/// Whether the record `h` is in the project of the work with this row ID. A damaged store may link across projects, and
/// nothing of the far side may show.
fn beside(work: &str, h: &str) -> String {
    format!("{h}.project=(SELECT project FROM record WHERE id={work})")
}
/// The records that carry a PDF of the work with this row ID: the work itself, if imported so, and the notes for it.
fn carriers(work: &str) -> String {
    format!("SELECT {work} UNION ALL SELECT e.src FROM edge e JOIN record h ON h.id=e.src AND h.head=e.sn
      WHERE e.dst={work} AND e.rel='context' AND h.kind='note' AND h.origin='local' AND {}", beside(work, "h"))
}

/// What waits in the inbox of a project, ten files at a time.
pub fn inbox(db: &Db, at: Folders, slug: &str, offset: usize) -> Result<Vec<String>> {
    let Some(folder) = inbox_of(at, slug) else {
        // One that the operator named must be there.
        return if at.inbox.is_some() { Err("cannot read the inbox".into()) } else { Ok(Vec::new()) };
    };
    let entries = fs::read_dir(&folder).map_err(|_| "cannot read the inbox")?;
    let names = entries.filter_map(|e| e.ok()?.file_name().into_string().ok());
    let mut names: Vec<_> = names.filter(|n| is_pdf_name(n)).collect();
    names.sort();
    let mut rows = Vec::new();
    for name in names.iter().skip(offset).take(FILES) {
        let (size, digest, why) = match receive(at, slug, name).and_then(|data| Ok(data.ok_or(ABSENT)?)) {
            Ok(data) => (data.len().to_string(), q(&sha256(&data)), "NULL".into()),
            Err(e) => ("NULL".into(), "NULL".into(), q(&e.text)),
        };
        rows.push(db.one(&format!(
            "WITH holding AS MATERIALIZED (SELECT w.uid FROM record w WHERE w.project={} AND w.kind='work' AND EXISTS
               (SELECT 1 FROM attachment a WHERE a.digest={digest} AND a.id IN ({})))
             SELECT json_object('name',{},'size',{size},'sha256',{digest},'problem',{why},'work_count',(SELECT count(*) FROM holding),
               'works',json((SELECT json_group_array(uid) FROM (SELECT uid FROM holding ORDER BY uid LIMIT {WORKS}))))",
            q(slug), carriers("w.id"), q(name)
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
    let (mut file, length) = stored(dir, digest).ok_or(DAMAGED)?;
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

/// Opens a stored document, never through a link, not even one in place of the directory.
fn stored(dir: &Path, digest: &str) -> Option<(File, u64)> {
    let folder = dir.join("documents");
    if is_folder(&folder) { open(&folder.join(digest)) } else { None }
}

/// Whether every listed document is there, whole and unchanged.
pub fn intact(db: &Db, dir: &Path) -> Result<bool> {
    let listed = db.query("SELECT digest||' '||size FROM document")?;
    let folder = dir.join("documents");
    let usable = is_folder(&folder) || fs::symlink_metadata(&folder).is_err();
    Ok(usable && listed.iter().all(|row| {
        let (digest, size) = row.split_once(' ').unwrap_or_default();
        let file = stored(dir, digest).filter(|(_, length)| length.to_string() == size);
        // An import may have brought files of any size, so none is held in memory.
        file.and_then(|(file, _)| crate::papers::digest(file).ok())
            .is_some_and(|(found, length)| found == digest && length.to_string() == size)
    }))
}

/// Makes what a file or directory holds durable.
fn sync(path: &Path) -> io::Result<()> {
    #[cfg(test)]
    if FAULT.with_borrow(|fault| fault.as_deref() == Some(path)) {
        return Err(io::ErrorKind::Other.into());
    }
    File::open(path)?.sync_all()
}
#[cfg(test)]
thread_local! {
    /// The path whose sync fails in this thread.
    pub static FAULT: std::cell::RefCell<Option<std::path::PathBuf>> = const { std::cell::RefCell::new(None) };
}

/// Puts a document in place in one step, whole. The caller makes its name durable.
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
    done
}

/// Attaches the PDF that the new record in `input` names. The file is stored before COMMIT, so a failure can only leave an
/// unlisted file, which a retry uses. A PDF that the project already has may be gone from the inbox, but if a file of that
/// name is there, it must be the same.
pub fn attach(db: &Db, at: Folders) -> Result<()> {
    let dir = at.store;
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
    let received = receive(at, &slug, &name)?;
    if received.as_ref().is_some_and(|data| sha256(data) != digest) {
        return Err("PDF in the inbox has changed".into());
    }
    if received.is_none() && known(&format!("SELECT id FROM record WHERE project={}", q(&slug)))? != "1" {
        return Err(ABSENT.into());
    }
    let folder = dir.join("documents");
    let saved = folder.join(&digest);
    let size = match received {
        Some(data) if fs::symlink_metadata(&saved).is_err() => {
            let made = fs::DirBuilder::new().mode(0o700).create(&folder);
            if (made.is_err() && !is_folder(&folder)) || place(&folder, &digest, &data).is_err() {
                return Err("cannot store the PDF".into());
            }
            data.len()
        }
        _ => {
            if !is_folder(&folder) {
                return Err(DAMAGED.into());
            }
            let data = read_pdf(&saved, DAMAGED)?;
            if sha256(&data) != digest {
                return Err(DAMAGED.into());
            }
            data.len()
        }
    };
    // Also for a file found here: the attempt that left it may have failed before this.
    if [saved.as_path(), folder.as_path(), dir].into_iter().try_for_each(sync).is_err() {
        return Err("cannot store the PDF".into());
    }
    if db.one(&format!("SELECT count(*) FROM document WHERE digest='{digest}' AND size!={size}"))? != "0" {
        return Err(DAMAGED.into());
    }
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

/// White space as Python sees it.
fn space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}
/// Whether this is a whole DOI, without a link or anything else around it.
fn is_doi(x: &str) -> bool {
    let digits = |x: &str| x.bytes().all(|b| b.is_ascii_digit());
    let Some((lead, rest)) = x.strip_prefix("10.").and_then(|x| x.split_once('/')) else {
        return false;
    };
    let mut parts = lead.split('.');
    parts.next().is_some_and(|x| (4..=9).contains(&x.len()) && digits(x))
        && parts.all(|x| !x.is_empty() && digits(x)) && !rest.is_empty() && !x.contains(space)
}
/// The one form in which DOIs are compared, of a text that is one in any spelling that `rkb-mcp` accepts and exports.
/// A small letter may compose where its capital does not, and the other way round.
fn doi(text: &str) -> Option<String> {
    let text = nfc(text).to_ascii_lowercase();
    let text = text.trim_matches(space);
    let link = ["https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/"];
    let bare = text.strip_prefix("doi:").map(|x| x.trim_start_matches(space));
    let bare = bare.or_else(|| link.iter().find_map(|x| text.strip_prefix(x))).unwrap_or(text);
    is_doi(bare).then(|| nfc(bare).into_owned())
}
/// The notes that describe the work with this row ID.
fn describing(work: &str) -> String {
    format!("SELECT n.id FROM edge e JOIN current n ON n.id=e.src AND n.head=e.sn WHERE e.dst={work} AND e.rel='context'
      AND n.kind='note' AND n.origin='local' AND json_type(n.body,'$.csl') IS 'object' AND {}", beside(work, "n"))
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

/// The works of a project as a bibliography. `find` is a UID, a DOI, a citation key or a phrase. If all of it is a DOI,
/// only works with that DOI are found. Each work has its PDFs from the given one onward, or, without that, the state of
/// the bibliography.
pub fn bibliography(
    db: &Db,
    project: &str,
    find: Option<&str>,
    (page, pdfs): (&Page, Option<usize>),
    only: &str,
) -> Result<Vec<String>> {
    // Every query here sees one snapshot.
    db.query("BEGIN")?;
    let works = format!("(SELECT *,{} project FROM ({}))", q(project), entries(project));
    let chosen = match find {
        None => "1".into(),
        Some(f) if f.trim().is_empty() => return Err("empty phrase".into()),
        Some(f) => {
            let whole = doi(f);
            // Another text, such as a publisher's link, may end with one.
            let wanted = whole.clone().or_else(|| doi(&f[f.find("10.")?..]));
            let mut same = Vec::new();
            if wanted.is_some() {
                let all = format!("SELECT id||' '||(csl->>'DOI') FROM {works} WHERE {only} AND csl->>'DOI' IS NOT NULL");
                let all = db.query_within(&all, usize::MAX)?;
                let found = all.iter().filter_map(|row| row.split_once(' ')).filter(|(_, text)| doi(text) == wanted);
                same.extend(found.map(|(id, _)| id.to_owned()));
            }
            let same = format!("id IN ({})", same.join(","));
            if whole.is_some() {
                same
            } else {
                let phrase = q(&format!("\"{}\"", f.replace('"', "\"\"")));
                let found = format!("(SELECT rowid FROM search WHERE search MATCH {phrase})");
                let f = q(f.trim());
                format!("(uid={f} OR csl->>'citation-key'={f} OR {same} OR id IN {found} OR sid IN {found})")
            }
        }
    };
    // Imports and earlier versions may have used one key twice, or an unusable one. No work is exported under those.
    let key = "(csl->>'citation-key')";
    let fine = usable(key);
    let shared = format!("SELECT lower({key}) FROM ({}) WHERE {fine} GROUP BY 1 HAVING count(*)>1", entries(project));
    let own = format!("CASE WHEN {fine} AND lower({key}) NOT IN ({shared}) THEN {key} END");
    let more = if let Some(from) = pdfs {
        let carriers = carriers("w.id");
        format!("'pdf_count',(SELECT count(*) FROM attachment WHERE id IN ({carriers})),
      'pdfs',json((SELECT json_group_array(json_object('uid',uid,'title',title,'sha256',digest,'size',size)) FROM
        (SELECT p.uid,substr(p.title,1,{TITLE}) title,d.digest,d.size FROM attachment a JOIN document d USING(digest) JOIN current p ON p.id=a.id
         WHERE a.id IN ({carriers}) ORDER BY p.uid LIMIT {PDFS} OFFSET {})))", within(from, 0, 1_000_000)?)
    } else {
        // Revisions never change, so these numbers stand for all that an export could show.
        let state = format!("SELECT uid||' '||head||' '||coalesce(sid||' '||shead,'') FROM {works} WHERE {only} ORDER BY id");
        format!("'state','{}'", sha256(db.query_within(&state, usize::MAX)?.join("\n").as_bytes()))
    };
    db.query(&format!("SELECT json_object('uid',uid,'revision',head,'origin',origin,'key',{own},
      'entry',json(CASE WHEN suid IS NOT NULL THEN json_object('uid',suid,'revision',shead) END),'csl',json(csl),{more}) FROM {works} w
      WHERE {chosen} AND {only} ORDER BY title,uid {}", page.sql()?))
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
            line("csl->>'DOI'"), line("csl->>'citation-key'"), line(r#"csl->>'$.issued."date-parts"[0][0]'"#),
            line("apart"), line("csl->>'title'"), entries(project)
        ))?;
        Ok(rows.iter().map(|row| {
            let mut parts = row.split('\n').map(String::from);
            let mut next = || parts.next().unwrap_or_default();
            let (uid, doi, key, year, apart) = (next(), doi(&next()).unwrap_or_default(), next().to_lowercase(), next(), next());
            let title = nfc(&next()).chars().filter(|c| c.is_alphanumeric()).flat_map(char::to_lowercase).collect();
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
/// The revision before the one just added.
const PREVIOUS: &str = "input JOIN record r ON r.uid=j->>'uid' JOIN revision v ON v.id=r.id AND v.n=r.head-1";
/// The works that the previous revision was linked to.
const LINKED: &str = "SELECT e.dst FROM edge e JOIN record d ON d.id=e.dst WHERE e.src=r.id AND e.sn=r.head-1 AND e.rel='context' AND d.kind='work' AND d.project=r.project";

/// Holds an ordinary write to the same rules where it touches an entry or an attachment, so that none can be made
/// twice, lost or moved to another work by it. Retries of earlier writes do not come here.
pub fn guard(db: &Db) -> Result<()> {
    let yes = |sql: String| Ok::<_, Error>(db.one(&sql)? == "1");
    // Whatever `csl` is, it makes this an entry, so that one of the wrong type is refused instead of passing as plain.
    let entry = yes("SELECT coalesce(json_type(j,'$.body.csl') IS NOT NULL AND (j->>'kind'='work' OR (j->>'kind'='note'
        AND EXISTS (SELECT 1 FROM pins WHERE rel='context' AND dk='work'))),0) FROM input".into())?;
    if entry {
        return cite(db);
    }
    if yes(format!("SELECT EXISTS (SELECT 1 FROM {PREVIOUS} WHERE json_type(v.body,'$.csl') IS 'object'
        AND (r.kind='work' OR (r.kind='note' AND EXISTS ({LINKED}))))"))? {
        return Err("record is an entry, revise it as one".into());
    }
    if yes(format!("SELECT EXISTS (SELECT 1 FROM pins p JOIN attachment a ON a.id=p.src WHERE p.k='note' AND p.rel='context'
        AND p.dk='work' AND (SELECT count(*) FROM attachment o WHERE o.digest=a.digest AND o.id IN ({}))>1)", carriers("p.dst")))? {
        return Err("PDF is already attached to this work".into());
    }
    Ok(())
}
/// Whether a citation key can stand in an export as it is. ASCII has only one form of each character, so keys that differ
/// here also differ there. The form that an export gives to a work without a key is not one.
fn usable(key: &str) -> String {
    format!("(typeof({key})='text' AND length({key}) BETWEEN 1 AND 200 AND {key} NOT GLOB '*[^A-Za-z0-9_:.+/@!?*&;|-]*'
      AND NOT (length({key})=36 AND lower({key}) GLOB 'rkb-*' AND lower(substr({key},5)) NOT GLOB '*[^0-9a-f]*'))")
}
/// The zeros of the decimal digits of Unicode 15.0. Each has the other nine after it. Python reads them all in a date.
const ZEROS: [u32; 68] = [
    0x30, 0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6,
    0xd66, 0xde6, 0xe50, 0xed0, 0xf20, 0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80,
    0x1a90, 0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0, 0xa900, 0xa9d0, 0xa9f0, 0xaa50, 0xabf0,
    0xff10, 0x104a0, 0x10d30, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0, 0x11450, 0x114d0, 0x11650, 0x116c0,
    0x11730, 0x118e0, 0x11950, 0x11c50, 0x11d50, 0x11da0, 0x11f50, 0x16a60, 0x16ac0, 0x16b50, 0x1d7ce, 0x1d7d8,
    0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0, 0x1e4f0, 0x1e950, 0x1fbf0,
];
/// Whether Python can read and write again every number in this JSON text, and all that is nested in it.
fn readable(json: &str) -> bool {
    let (mut depth, mut rest) = (0, json.as_bytes());
    while let Some((first, after)) = rest.split_first() {
        rest = after;
        match first {
            b'"' => while let Some((c, after)) = rest.split_first() {
                rest = if *c == b'\\' { &after[1..] } else { after };
                if *c == b'"' {
                    break;
                }
            },
            b'[' | b'{' => depth += 1,
            b']' | b'}' => depth -= 1,
            b'-' | b'0'..=b'9' => {
                let end = rest.iter().position(|b| !b"0123456789+-.eE".contains(b)).unwrap_or(rest.len());
                let (more, after) = rest.split_at(end);
                let whole = more.iter().all(u8::is_ascii_digit);
                let digits = more.len() + usize::from(*first != b'-');
                let text = format!("{}{}", *first as char, std::str::from_utf8(more).unwrap_or_default());
                let fine = if whole { digits <= 4300 } else { text.parse::<f64>().is_ok_and(f64::is_finite) };
                if !fine {
                    return false;
                }
                rest = after;
            }
            _ => {}
        }
        if depth > 400 {
            return false;
        }
    }
    true
}
/// Whether the item in `input` has the form in which `rkb-mcp` stores one, whoever wrote it. So every entry can be
/// exported, and equal text is equal.
fn normal(db: &Db) -> Result<bool> {
    let shaped = db.one("SELECT NOT EXISTS (SELECT 1 FROM json_each(j,'$.body.csl') WHERE CASE
        WHEN key='id' THEN 1
        WHEN key IN ('type','title','container-title','publisher','abstract','DOI','URL','citation-key') THEN type!='text'
        WHEN key IN ('volume','issue','page') THEN type NOT IN ('text','integer','real')
        WHEN key='author' THEN type!='array'
        WHEN key='issued' THEN type!='object' ELSE 0 END)
      AND NOT EXISTS (SELECT 1 FROM json_each(j,'$.body.csl.author') a WHERE a.type!='object' OR EXISTS
        (SELECT 1 FROM json_each(CASE a.type WHEN 'object' THEN a.value ELSE '{}' END) WHERE type!='text' AND
         key IN ('family','given','literal','suffix','dropping-particle','non-dropping-particle')))
      AND coalesce(json_type(j,'$.body.csl.issued.\"date-parts\"')='array'
        AND json_array_length(j,'$.body.csl.issued.\"date-parts\"') BETWEEN 1 AND 2,
        json_type(j,'$.body.csl.issued.\"date-parts\"') IS NULL)
      AND NOT EXISTS (SELECT 1 FROM json_each(j,'$.body.csl.issued.\"date-parts\"') d WHERE d.type!='array'
        OR json_array_length(j,d.fullkey) NOT BETWEEN 1 AND 3 OR EXISTS
        (SELECT 1 FROM json_each(CASE d.type WHEN 'array' THEN d.value ELSE '[]' END) WHERE type!='integer' OR NOT
         CASE key WHEN 0 THEN value BETWEEN -9999 AND 9999 AND value!=0 WHEN 1 THEN value BETWEEN 1 AND 16
         ELSE value BETWEEN 1 AND 31 END)) FROM input")?;
    if shaped != "1" {
        return Ok(false);
    }
    if !readable(&db.one("SELECT j->'$.body.csl' FROM input")?) {
        return Ok(false);
    }
    let blank = |text: &str| text.chars().all(space);
    let link = |x: &str| {
        let (scheme, rest) = x.split_once("://").unwrap_or_default();
        ["http", "https"].iter().any(|s| scheme.eq_ignore_ascii_case(s)) && !rest.is_empty() && !x.contains(space)
    };
    let fields = db.query("SELECT key||char(10)||atom FROM input,json_each(j,'$.body.csl') WHERE key IN
        ('type','title','container-title','publisher','abstract','DOI','URL','citation-key')")?;
    let fine = fields.iter().filter_map(|row| row.split_once('\n')).all(|(key, x)| match key {
        "type" => x.starts_with(|c: char| c.is_ascii_lowercase()) && x.chars().all(|c| c.is_ascii_lowercase() || "_-".contains(c)),
        "DOI" => is_doi(x) && !x.bytes().any(|b| b.is_ascii_uppercase()),
        "URL" => link(x),
        _ => !blank(x),
    });
    let names = db.query("SELECT coalesce(nullif(value->>'family',''),value->>'literal','')
        FROM input,json_each(j,'$.body.csl.author')")?;
    // A date in words is kept, but not one that has a place in date-parts.
    let words = db.query("SELECT coalesce(j->>'$.body.csl.issued.raw',j->>'$.body.csl.issued.literal','') FROM input
        WHERE json_type(j,'$.body.csl.issued.\"date-parts\"') IS NULL")?;
    let date = |text: &String| {
        let digit = |c: char| ZEROS.iter().any(|zero| (*zero..zero + 10).contains(&(c as u32)));
        let parts: Vec<_> = text.trim_matches(space).split('-').map(|x| (x.chars().count(), x.chars().all(digit))).collect();
        parts.len() <= 3 && parts.iter().enumerate().all(|(i, (count, digits))| {
            *digits && if i == 0 { *count == 4 } else { (1..=2).contains(count) }
        })
    };
    // rkb_cite may leave a DOI in another form, and a retry must stay the same. It is composed where it is compared.
    let texts = "FROM input,json_tree(j,'$.body.csl') WHERE fullkey!='$.body.csl.DOI' AND";
    let texts = db.query(&format!("SELECT atom {texts} type='text' UNION ALL SELECT key {texts} typeof(key)='text'"))?;
    Ok(fine && !names.iter().any(|x| blank(x)) && !words.iter().any(date) && texts.iter().all(|x| nfc(x) == *x))
}
/// Holds the record in `input`, already added, to the rules for an entry, and refuses a second one for the same work.
pub fn cite(db: &Db) -> Result<()> {
    let valid = db.one(&format!(
        "SELECT coalesce((j->>'kind') IN ('work','note') AND json_type(j,'$.body.csl')='object'
      AND NOT EXISTS (SELECT 1 FROM json_each(j,'$.body') WHERE key NOT IN ('csl','distinct_from'))
      AND coalesce(json_type(j,'$.body.distinct_from'),'array')='array'
      AND NOT EXISTS (SELECT 1 FROM json_each(j,'$.body.distinct_from') WHERE type!='text' OR length(atom)!=32
        OR atom GLOB '*[^0-9a-f]*')
      AND json_type(j,'$.body.csl.type')='text' AND json_type(j,'$.body.csl.title')='text'
      AND j->>'$.body.csl.title'=j->>'title'
      AND (json_type(j,'$.body.csl.\"citation-key\"') IS NULL OR {})
      AND (j->>'kind'='work' OR (SELECT count(*)=1 AND min(rel='context' AND dk='work') FROM pins)),0) FROM input",
        usable("(j->>'$.body.csl.\"citation-key\"')")
    ))?;
    if valid != "1" || !normal(db)? {
        return Err("invalid entry".into());
    }
    // Its own PDF would come along to the work, past the rules for attachments.
    if db.one("SELECT count(*) FROM input JOIN record r ON r.uid=j->>'uid' JOIN attachment a ON a.id=r.id")? != "0" {
        return Err("attachment cannot be an entry".into());
    }
    let bare = "json_type(v.body,'$.csl') IS NOT 'object'";
    if db.one(&format!("SELECT count(*) FROM {PREVIOUS} WHERE {bare}"))? != "0" {
        return Err("record is not an entry, describe the work with about".into());
    }
    if db.one(&format!("SELECT count(*) FROM {PREVIOUS} WHERE r.kind='note' AND EXISTS ({LINKED})
        AND (SELECT dst FROM pins) NOT IN ({LINKED})"))? != "0" {
        return Err("entry belongs to another work".into());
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
