//! Small, synchronous adapter for the system SQLite library.
//! All statements return zero or more single-column text rows.
use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::path::Path;
use std::ptr;

pub type Result<T> = std::result::Result<T, String>;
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
    fn sqlite3_exec(
        db: *mut c_void,
        sql: *const c_char,
        callback: Callback,
        context: *mut c_void,
        error: *mut *mut c_char,
    ) -> c_int;
    fn sqlite3_errmsg(db: *mut c_void) -> *const c_char;
    fn sqlite3_busy_timeout(db: *mut c_void, ms: c_int) -> c_int;
}

// Never interpolate user strings as SQL identifiers or operators.
pub fn literal(s: &str) -> String {
    format!("'{}'", s.replace('\'', "''"))
}

pub struct Db(*mut c_void);
impl Drop for Db {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: the handle belongs exclusively to this object.
            unsafe {
                sqlite3_close(self.0);
            }
        }
    }
}

// SAFETY: sqlite3_exec calls synchronously with count valid fields. The
// context points at query's live vector. No borrowed C storage escapes.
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
    (*(ctx as *mut Vec<String>)).push(text.to_owned());
    0
}

impl Db {
    pub fn open(file: &Path, write: bool, create: bool) -> Result<Self> {
        let filename =
            CString::new(file.as_os_str().as_encoded_bytes()).map_err(|_| "invalid path")?;
        let mut db = Db(ptr::null_mut());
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
            if sqlite3_open_v2(filename.as_ptr(), &mut db.0, flags, ptr::null()) != 0 {
                return Err("cannot open store".into());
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
        let sql = CString::new(sql).map_err(|_| "NUL in query")?;
        let mut rows: Vec<String> = Vec::new();
        // SAFETY: the handle, input and callback storage live through exec.
        unsafe {
            if sqlite3_exec(
                self.0,
                sql.as_ptr(),
                collect,
                (&mut rows as *mut Vec<String>).cast(),
                ptr::null_mut(),
            ) != 0
            {
                return Err(CStr::from_ptr(sqlite3_errmsg(self.0))
                    .to_string_lossy()
                    .into_owned());
            }
        }
        Ok(rows)
    }
    pub fn one(&self, sql: &str) -> Result<String> {
        let mut rows = self.query(sql)?;
        if rows.len() != 1 {
            return Err("expected one result".into());
        }
        Ok(rows.remove(0))
    }
}
