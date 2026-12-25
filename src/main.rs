mod db;
use db::{literal as q, Db, Result};
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::{
    env, fs,
    io::{self, Read, Write},
    path::PathBuf,
};

const HELP: &str = "rkb [--store DIR] [--project SLUG [--allow-write]] COMMAND
  init | projects | stats | doctor
  search PROJECT PHRASE [KIND|-] [LIMIT] [OFFSET]
  list PROJECT KIND|- [LIMIT] [OFFSET]
  show UID [REVISION] | history UID | links UID [LIMIT] [OFFSET]
  write REQUEST_ID  (one JSON object on standard input)
--project limits any command except init, doctor and write to one existing project
--allow-write also permits write there, without a project field; otherwise it only goes with projects";
fn num(args: &[String], i: usize, default: usize, max: usize) -> Result<usize> {
    let v = if let Some(x) = args.get(i) {
        x.parse().map_err(|_| "invalid integer")?
    } else {
        default
    };
    if v > max || (default != 0 && v == 0) {
        return Err("number out of range".into());
    }
    Ok(v)
}
fn page(a: &[String], i: usize) -> Result<String> {
    Ok(format!(
        "LIMIT {} OFFSET {}",
        num(a, i, 20, 200)?,
        num(a, i + 1, 0, 1_000_000)?
    ))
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
fn write(db: &Db, request: &str, scope: Option<&str>) -> Result<Vec<String>> {
    if request.is_empty() || request.len() > 128 {
        return Err("invalid request id".into());
    }
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"._:-".contains(&b);
    if scope.is_some() && !request.bytes().all(plain) {
        return Err("invalid request id".into());
    }
    let mut input = String::new();
    io::stdin()
        .take(1_048_577)
        .read_to_string(&mut input)
        .map_err(|_| "input must be UTF-8")?;
    if input.len() > 1_048_576 {
        return Err("input too large".into());
    }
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
    db.query("BEGIN IMMEDIATE")?;
    // Any error rolls back on closing this one-command connection.
    known(db, scope)?;
    let receipt=format!("SELECT json_object('uid',uid,'revision',n) FROM receipt JOIN record USING(id) WHERE request={request} AND {owner}");
    if let Some(found) = db
        .query(&format!(
            "SELECT payload={payload} FROM receipt WHERE request={request}"
        ))?
        .first()
    {
        if found != "1" {
            return Err("request id reused with different data".into());
        }
        return Ok(vec![db.one(&receipt)?]);
    }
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
    db.query(&format!("INSERT INTO edge(src,sn,rel,dst,dn) SELECT src,sn,rel,dst,dn FROM pins;
      INSERT INTO receipt SELECT {request},{payload},id,head FROM record,input WHERE uid=j->>'uid'; COMMIT;"))?;
    db.query(&receipt)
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
    if allow && (scope.is_none() || !["projects", "write"].contains(&args[0].as_str())) {
        return Err("--allow-write needs --project SLUG, and projects or write".into());
    }
    if scope.is_some() && !allow && ["init", "doctor", "write"].contains(&args[0].as_str()) {
        return Err("command not available with --project".into());
    }
    let dir = if let Some(p) = store {
        PathBuf::from(p)
    } else if let Some(p) = env::var_os("RKB_HOME") {
        PathBuf::from(p)
    } else {
        PathBuf::from(env::var_os("HOME").ok_or("missing home")?).join(".local/share/rkb")
    };
    let a = args.as_slice();
    let init = a[0] == "init" && a.len() == 1;
    if init {
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&dir)
            .map_err(|_| "store requires a fresh directory under an existing parent")?;
    }
    // Rebuilding from components drops a trailing slash, which would follow a link.
    if dir.components().collect::<PathBuf>().is_symlink() {
        return Err("linked store refused".into());
    }
    // An absolute path cannot be taken for an SQLite URI.
    let file = dir
        .canonicalize()
        .map_err(|_| "cannot open store")?
        .join("store.db");
    for suffix in ["", "-wal", "-shm", "-journal"] {
        let mut path = file.clone().into_os_string();
        path.push(suffix);
        if let Ok(m) = fs::symlink_metadata(path) {
            if !m.is_file() || m.nlink() > 1 {
                return Err("linked or special store file refused".into());
            }
        }
    }
    let db = Db::open(&file, allow || a[0] == "write", init)?;
    // Filters rows to the scoped project, if any, before paging.
    let only = |column: &str| match &scope {
        Some(p) => format!("{column}={}", q(p)),
        None => "1".into(),
    };
    known(&db, scope.as_deref())?;
    let rows=match (a[0].as_str(),a.len()){
        ("init",1)=>vec!["{\"schema\":1}".into()],
        ("projects",1)=>{
            // With --allow-write this proves, without changing anything, that a write could start. On read-only
            // files SQLite lets BEGIN IMMEDIATE pass and refuses only a statement that writes.
            let access=if allow {
                db.query("BEGIN IMMEDIATE; UPDATE project SET title=title WHERE 0")?;
                ",'access','write'"
            }else{""};
            db.query(&format!("SELECT json_object('project',slug,'title',title{access}) FROM project WHERE {} ORDER BY slug",only("slug")))?
        }
        ("stats",1)=>db.query(&format!("SELECT json_object('project',project,'origin',origin,'kind',kind,'count',count(*)) FROM record WHERE {} GROUP BY project,origin,kind ORDER BY 1",only("project")))?,
        ("doctor",1)=>{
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
            db.query("SELECT json_object('integrity','ok','records',(SELECT count(*) FROM record),'edges',(SELECT count(*) FROM edge),'documents',(SELECT count(*) FROM document))")?
        }
        ("show",2..=3)|("history",2)=>{
            let mut filter=String::new();
            if a[0]=="show"{filter=if a.len()==2{"AND n=head".into()}else{format!("AND n={}",num(a,2,1,i32::MAX as usize)?)};}
            db.query(&format!("SELECT json_object('project',project,'uid',uid,'revision',n,'kind',kind,'origin',origin,
            'title',title,'text',text,'body',json(body),'created',created,'document',digest) FROM record JOIN revision USING(id)
            LEFT JOIN attachment USING(id) WHERE uid={} AND {} {filter} ORDER BY n DESC",q(&a[1]),only("project")))?
        }
        ("links",2..=4)=>{
            let uid=q(&a[1]);
            db.query(&format!("SELECT json_object('direction',CASE WHEN src=r.id THEN 'out' ELSE 'in' END,
            'relation',rel,'detail',json(detail),'uid',other.uid,'kind',other.kind,'title',v.title,'revision',v.n,
            'own_revision',CASE WHEN src=r.id THEN sn ELSE dn END,'stale',sn!=s.head OR dn!=d.head)
            FROM record r JOIN edge ON (src=r.id OR dst=r.id) JOIN record s ON s.id=src JOIN record d ON d.id=dst
            JOIN record other ON other.id=CASE WHEN src=r.id THEN dst ELSE src END
            JOIN revision v ON v.id=other.id AND v.n=CASE WHEN src=r.id THEN dn ELSE sn END
            WHERE r.uid={uid} AND {} AND s.project=d.project AND (src!=r.id OR sn=r.head) ORDER BY rel,other.uid,sn,dn,detail,src=r.id {}",only("r.project"),page(a,2)?))?
        }
        ("list",3..=5)|("search",3..=6)=>{
            let search=a[0]=="search";
            let kind=if search{a.get(3).map(String::as_str).unwrap_or("-")}else{&a[2]};
            let filter=if kind=="-" {String::new()}else{format!("AND c.kind={}",q(kind))};
            let (join,clause,order,snip)=if search{
                if a[2].trim().is_empty(){return Err("empty phrase".into());}
                let phrase=format!("\"{}\"",a[2].replace('"',"\"\""));
                ("JOIN search ON search.rowid=c.id AND search.title=c.title AND search.text=c.text",format!("AND search MATCH {}",q(&phrase)),
                // Rank weighs words by every project's text, so a scoped search does not use it.
                if scope.is_some(){"c.title,c.uid"}else{"rank,c.uid"},"snippet(search,-1,'[',']','…',26)")
            }else{("",String::new(),"c.title,c.uid","substr(c.text,1,180)")};
            db.query(&format!("SELECT json_object('uid',c.uid,'revision',c.head,'kind',c.kind,'origin',c.origin,
             'title',c.title,'snippet',{snip}) FROM current c {join} WHERE c.project={} AND {} {filter} {clause}
             ORDER BY {order} {}",q(&a[1]),only("c.project"),page(a,if search{4}else{3})?))?
        }
        ("write",2)=>write(&db,&a[1],scope.as_deref())?,
        _=>return Err(HELP.into())
    };
    writeln!(io::stdout(), "[{}]", rows.join(",")).map_err(|_| "cannot write output".into())
}
fn main() {
    if let Err(e) = run() {
        eprintln!("rkb: {e}");
        std::process::exit(1);
    }
}
