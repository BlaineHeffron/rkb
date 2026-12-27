use rkb::{create, Act, Error, Outcome, Page, Query, Result, Session, MAX_INPUT};
use std::{
    env,
    io::{self, Read, Write},
    path::PathBuf,
};

const HELP: &str = "rkb [--store DIR] [--project SLUG [--allow-write]] COMMAND
  init | projects | stats | doctor
  search PROJECT PHRASE [KIND|-] [LIMIT] [OFFSET]
  list PROJECT KIND|- [LIMIT] [OFFSET]
  show UID [REVISION] | history UID | links UID [LIMIT] [OFFSET]
  bib PROJECT UID|DOI|KEY|PHRASE|- [LIMIT] [OFFSET] [PDF_OFFSET] | pdf UID [OFFSET]
  entries PROJECT UID|DOI|KEY|PHRASE|- [LIMIT] [OFFSET]  (as bib, for an export)
  write REQUEST_ID  (one JSON object on standard input)
  inbox [OFFSET] | cite REQUEST_ID | attach REQUEST_ID  (only with --allow-write; the last two as write)
--project limits any command except init, doctor and write to one existing project
--allow-write also permits write there, without a project field; otherwise it only goes with projects,
  inbox, cite and attach";
/// The commands that need permission to write.
const WRITERS: [&str; 4] = ["write", "cite", "attach", "inbox"];
fn num(args: &[String], i: usize, default: usize) -> Result<usize> {
    match args.get(i) {
        Some(x) => Ok(x.parse().map_err(|_| "invalid integer")?),
        None => Ok(default),
    }
}
fn page(a: &[String], i: usize) -> Result<Page> {
    Ok(Page {
        limit: num(a, i, 20)?,
        offset: num(a, i + 1, 0)?,
    })
}
fn kind(a: &[String], i: usize) -> Option<&str> {
    a.get(i).map(String::as_str).filter(|k| *k != "-")
}
fn print(rows: &[String]) -> Result<()> {
    Ok(writeln!(io::stdout(), "[{}]", rows.join(",")).map_err(|_| "cannot write output")?)
}
fn write(session: Session, request: &str) -> Result<Vec<String>> {
    session.check_request(request)?;
    let mut input = String::new();
    io::stdin()
        .take(MAX_INPUT as u64 + 1)
        .read_to_string(&mut input)
        .map_err(|_| "input must be UTF-8")?;
    match session.write(request, &input) {
        Outcome::Committed(r) | Outcome::Replayed(r) => Ok(vec![r.json]),
        Outcome::Rejected(e) => Err(e),
        Outcome::Unknown(e) => Err(Error {
            code: e.code,
            text: format!("write outcome is unknown, retry with the same request id and input: {e}"),
        }),
    }
}
fn run() -> Result<()> {
    let mut args = env::args_os()
        .skip(1)
        .map(|a| a.into_string().map_err(|_| "arguments must be UTF-8"))
        .collect::<std::result::Result<Vec<_>, _>>()?;
    if args.is_empty() || args[0] == "--help" {
        println!("{HELP}");
        return Ok(());
    }
    let (mut store, mut scope, mut allow) = (None, None, false);
    loop {
        let option = match args[0].as_str() {
            "--store" => &mut store,
            "--project" => &mut scope,
            "--allow-write" if !allow && args.len() > 1 => {
                allow = true;
                args.remove(0);
                continue;
            }
            _ => break,
        };
        if args.len() < 3 || option.is_some() {
            return Err(HELP.into());
        }
        args.remove(0);
        *option = Some(args.remove(0));
    }
    if allow && (scope.is_none() || args[0] != "projects" && !WRITERS.contains(&args[0].as_str())) {
        return Err("--allow-write needs --project SLUG, and projects or a command that writes".into());
    }
    let writes = WRITERS.contains(&args[0].as_str());
    if scope.is_some() && !allow && (writes || ["init", "doctor"].contains(&args[0].as_str())) {
        return Err("command not available with --project".into());
    }
    if writes && args[0] != "write" && !allow {
        return Err("command needs --project SLUG --allow-write".into());
    }
    let dir = if let Some(p) = store {
        PathBuf::from(p)
    } else if let Some(p) = env::var_os("RKB_HOME") {
        PathBuf::from(p)
    } else {
        PathBuf::from(env::var_os("HOME").ok_or("missing home")?).join(".local/share/rkb")
    };
    let a = args.as_slice();
    if a[0] == "init" && a.len() == 1 {
        create(&dir)?;
        return print(&[String::from("{\"schema\":1}")]);
    }
    let session = Session::open(&dir, scope.as_deref(), allow || a[0] == "write")?;
    let query = match (a[0].as_str(), a.len()) {
        ("projects", 1) => Query::Projects,
        ("stats", 1) => Query::Stats,
        ("doctor", 1) => Query::Doctor,
        ("show", 2..=3) => Query::Show {
            uid: &a[1],
            revision: if a.len() == 3 { Some(num(a, 2, 1)?) } else { None },
        },
        ("history", 2) => Query::History { uid: &a[1] },
        ("links", 2..=4) => Query::Links {
            uid: &a[1],
            page: page(a, 2)?,
        },
        ("list", 3..=5) => Query::List {
            project: &a[1],
            kind: kind(a, 2),
            page: page(a, 3)?,
        },
        ("search", 3..=6) => Query::Search {
            project: &a[1],
            phrase: &a[2],
            kind: kind(a, 3),
            page: page(a, 4)?,
        },
        ("bib", 3..=6) => Query::Bib {
            project: &a[1],
            find: kind(a, 2),
            page: page(a, 3)?,
            pdfs: num(a, 5, 0)?,
        },
        ("entries", 3..=5) => Query::Entries {
            project: &a[1],
            find: kind(a, 2),
            page: page(a, 3)?,
        },
        ("inbox", 1..=2) => Query::Inbox { offset: num(a, 1, 0)? },
        ("pdf", 2..=3) => Query::Pdf {
            uid: &a[1],
            offset: num(a, 2, 0)?,
        },
        ("write", 2) => return print(&write(session, &a[1])?),
        ("cite", 2) => return print(&write(session.acting(Act::Cite), &a[1])?),
        ("attach", 2) => return print(&write(session.acting(Act::Attach), &a[1])?),
        _ => return Err(HELP.into()),
    };
    print(&session.read(query)?)
}
fn main() {
    if let Err(e) = run() {
        eprintln!("rkb: {e}");
        std::process::exit(1);
    }
}
