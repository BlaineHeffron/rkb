//! Small, synchronous adapter for the system SQLite library.
//! All statements return zero or more single-column text rows.
use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::path::Path;
use std::{fmt, ptr};

/// `code` is SQLite's primary result code, or None when RKB itself found the problem.
#[derive(Clone, Debug, PartialEq)]
pub struct Error {
    pub code: Option<c_int>,
    pub text: String,
}
impl From<&str> for Error {
    fn from(text: &str) -> Self {
        Error {
            code: None,
            text: text.into(),
        }
    }
}
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str(&self.text)
    }
}

pub type Result<T> = std::result::Result<T, Error>;
type Callback =
    unsafe extern "C" fn(*mut c_void, c_int, *mut *mut c_char, *mut *mut c_char) -> c_int;
#[link(name = "sqlite3")]
extern "C" {
    fn sqlite3_open_v2(
        file: *const c_char,
        db: *mut *mut c_void,
        flags: c_int,
        vfs: *const c_char,
    ) -> c_int;
    fn sqlite3_close(db: *mut c_void) -> c_int;
    fn sqlite3_close_v2(db: *mut c_void) -> c_int;
    fn sqlite3_exec(
        db: *mut c_void,
        sql: *const c_char,
        callback: Callback,
        context: *mut c_void,
        error: *mut *mut c_char,
    ) -> c_int;
    fn sqlite3_get_autocommit(db: *mut c_void) -> c_int;
    fn sqlite3_errmsg(db: *mut c_void) -> *const c_char;
    fn sqlite3_busy_timeout(db: *mut c_void, ms: c_int) -> c_int;
}

// Never interpolate user strings as SQL identifiers or operators.
pub fn literal(s: &str) -> String {
    format!("'{}'", s.replace('\'', "''"))
}

/// The connection, and the most bytes that one query may collect.
pub struct Db(*mut c_void, usize);
impl Drop for Db {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: the handle belongs exclusively to this object.
            unsafe {
                sqlite3_close_v2(self.0);
            }
        }
    }
}

struct Found {
    rows: Vec<String>,
    left: usize,
    full: bool,
}
// SAFETY: sqlite3_exec calls synchronously with count valid fields. The
// context points at query's live result. No borrowed C storage escapes.
unsafe extern "C" fn collect(
    ctx: *mut c_void,
    count: c_int,
    values: *mut *mut c_char,
    _: *mut *mut c_char,
) -> c_int {
    if count != 1 || values.is_null() || (*values).is_null() {
        return 1;
    }
    let Ok(text) = CStr::from_ptr(*values).to_str() else {
        return 1;
    };
    let found = &mut *(ctx as *mut Found);
    // One more for the separator that a caller puts after each row.
    let Some(left) = found.left.checked_sub(text.len() + 1) else {
        found.full = true;
        return 1;
    };
    found.left = left;
    found.rows.push(text.to_owned());
    0
}

impl Db {
    pub fn open(file: &Path, write: bool, create: bool) -> Result<Self> {
        let filename =
            CString::new(file.as_os_str().as_encoded_bytes()).map_err(|_| "invalid path")?;
        let mut db = Db(ptr::null_mut(), usize::MAX);
        let flags = 0x01000000
            | if create {
                6
            } else if write {
                2
            } else {
                1
            }; // NOFOLLOW
               // SAFETY: filename is NUL-terminated and the output handle is unique.
        unsafe {
            let code = sqlite3_open_v2(filename.as_ptr(), &mut db.0, flags, ptr::null());
            if code != 0 {
                return Err(Error {
                    code: Some(code),
                    text: "cannot open store".into(),
                });
            }
            sqlite3_busy_timeout(db.0, 5000);
        }
        db.query("PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL; PRAGMA trusted_schema=OFF;")?;
        if create {
            db.query(include_str!("schema.sql"))?;
        }
        if db.query("pragma application_id; pragma user_version;")? != ["1380663857", "1"] {
            return Err("unknown store or schema".into());
        }
        Ok(db)
    }

    pub fn query(&self, sql: &str) -> Result<Vec<String>> {
        self.query_within(sql, self.1)
    }
    /// The same with another limit, for rows that are not part of a result.
    pub fn query_within(&self, sql: &str, most: usize) -> Result<Vec<String>> {
        let sql = CString::new(sql).map_err(|_| "NUL in query")?;
        let mut found = Found { rows: Vec::new(), left: most, full: false };
        // SAFETY: the handle, input and callback storage live through exec.
        let code = unsafe {
            sqlite3_exec(
                self.0,
                sql.as_ptr(),
                collect,
                (&mut found as *mut Found).cast(),
                ptr::null_mut(),
            )
        };
        if found.full {
            return Err("result is too large".into());
        }
        self.check(code)?;
        Ok(found.rows)
    }
    /// Makes any later query fail instead of collecting more bytes than this.
    pub fn limit(&mut self, most: usize) {
        self.1 = most;
    }
    fn check(&self, code: c_int) -> Result<()> {
        if code == 0 {
            return Ok(());
        }
        // SAFETY: the handle is open, and the message is copied before any other call.
        let text = unsafe { CStr::from_ptr(sqlite3_errmsg(self.0)) };
        Err(Error {
            code: Some(code),
            text: text.to_string_lossy().into_owned(),
        })
    }
    /// Whether no transaction is open. SQLite ends some by itself after an error.
    pub fn idle(&self) -> bool {
        // SAFETY: the handle is open.
        unsafe { sqlite3_get_autocommit(self.0) != 0 }
    }
    /// Closes the connection and confirms it. If this fails, SQLite releases it once nothing uses it.
    pub fn close(mut self) -> Result<()> {
        // SAFETY: the handle belongs exclusively to this object, and stays open on failure.
        self.check(unsafe { sqlite3_close(self.0) })?;
        self.0 = ptr::null_mut();
        Ok(())
    }
    /// Rolls back any open transaction, then closes. Success means that no lock or temporary object is left.
    pub fn end(self) -> Result<()> {
        if !self.idle() {
            self.query("ROLLBACK")?;
        }
        if !self.idle() {
            return Err("transaction still open".into());
        }
        self.close()
    }
    /// Makes closing fail, by leaving a statement unfinished until the guard is dropped.
    #[cfg(test)]
    pub fn obstruct(&self) -> Obstruction {
        let mut statement = ptr::null_mut();
        // SAFETY: the handle is open, the SQL is NUL-terminated and the tail may be null.
        let code = unsafe {
            sqlite3_prepare_v2(self.0, c"SELECT 1".as_ptr(), -1, &mut statement, ptr::null_mut())
        };
        assert!(code == 0 && !statement.is_null());
        Obstruction(statement)
    }
    pub fn one(&self, sql: &str) -> Result<String> {
        let mut rows = self.query(sql)?;
        if rows.len() != 1 {
            return Err("expected one result".into());
        }
        Ok(rows.remove(0))
    }
}

#[cfg(test)]
extern "C" {
    fn sqlite3_prepare_v2(
        db: *mut c_void,
        sql: *const c_char,
        len: c_int,
        statement: *mut *mut c_void,
        tail: *mut *const c_char,
    ) -> c_int;
    fn sqlite3_finalize(statement: *mut c_void) -> c_int;
}
#[cfg(test)]
pub struct Obstruction(*mut c_void);
#[cfg(test)]
impl Drop for Obstruction {
    fn drop(&mut self) {
        // SAFETY: the statement belongs to this object, and keeps its connection allocated until now.
        unsafe {
            sqlite3_finalize(self.0);
        }
    }
}
