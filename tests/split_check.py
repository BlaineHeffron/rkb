"""Run with python3 -I -B tests/split_check.py /absolute/path/to/rkb. Synthetic data only."""
import hashlib
import importlib.machinery
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types

TABLES = ("project", "imported", "record", "revision", "document", "attachment", "edge", "receipt")
SHARED, OWN = b"a synthetic paper that two domains cite", b"a synthetic paper for quokka only"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(store, *args, data=None):
    p = subprocess.run([exe, "--store", str(store), *args], input=data, capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout, p.stderr


def ask(store, *args, data=None):
    code, out, err = run(store, *args, data=data)
    assert code == 0, err
    return json.loads(out)


def tool(name, *args, cwd="/", stdout=subprocess.PIPE):
    return subprocess.run([sys.executable, "-I", "-S", "-B", str(tmp / "bin" / name), *map(str, args)], cwd=cwd,
                          env={"PATH": os.defpath, "RKB_HOME": str(tmp / "ambient")}, stdout=stdout,
                          stderr=subprocess.PIPE, text=True)


def look(root):
    """Everything about a directory tree but its access times."""
    return {p: (os.lstat(p).st_ino, os.lstat(p).st_mode, os.lstat(p).st_mtime_ns, os.lstat(p).st_ctime_ns,
                os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
            for p in (root, *root.rglob("*"))}


def content(store):
    db = sqlite3.connect(store / "store.db")
    try:
        return {t: db.execute(f"select * from {t}").fetchall() for t in TABLES}
    finally:
        db.close()


def exact(found):
    return {t: sorted(map(repr, rows)) for t, rows in found.items()}


def share(whole, slug):
    """What one domain should hold, worked out without the tool's own queries."""
    ids = {r[0] for r in whole["record"] if r[2] == slug}
    digests = {r[1] for r in whole["attachment"] if r[0] in ids}
    mine = dict(project=lambda r: r[0] == slug, imported=lambda r: r[0] == slug, record=lambda r: r[2] == slug,
                revision=lambda r: r[0] in ids, attachment=lambda r: r[0] in ids, document=lambda r: r[0] in digests,
                edge=lambda r: r[0] in ids and r[3] in ids, receipt=lambda r: r[2] in ids)
    return exact({t: [r for r in rows if mine[t](r)] for t, rows in whole.items()})


def record(kind, title, text, **more):
    return json.dumps(dict(kind=kind, title=title, text=text, **more))


exe = str(Path(sys.argv[1]).resolve())
os.umask(0o077)
with tempfile.TemporaryDirectory() as name:
    tmp = Path(name).resolve()
    (tmp / "bin").mkdir()
    for path in ("rkb-archive", "rkb-split"):
        shutil.copyfile(Path(__file__).resolve().parent.parent / "tools" / path, tmp / "bin" / path)
    shutil.copy(exe, tmp / "bin" / "rkb")

    # One library with three domains: both kinds of receipt, revised and stale evidence, imports, shared documents.
    library = tmp / "library"
    ask(library, "init")
    odd = ' {\t"project":"alpha", "kind":"work","title":"caf\\u00e9 \u6e2c\u5b9a",\n  "text":"quokka first draft", "body":{"mass":"1.2300"}}\n'
    sent = {}

    def put(slug, request, data, scoped=False):
        scope = ("--project", slug, "--allow-write") if scoped else ()
        sent[slug, request, scope] = data
        (sent[slug, request, scope, "receipt"],) = ask(library, *scope, "write", request, data=data)
        return sent[slug, request, scope, "receipt"]

    work = put("alpha", "a-work", odd)
    passage = put("alpha", "a-passage", record("passage", "Quoted", "quokka quote", project="alpha",
                  body={"locator": "p. 1"}, pins=[dict(work, rel="quotes")]))
    claim = put("alpha", "a-claim", record("claim", "Claimed", "quokka claim", project="alpha",
                pins=[dict(passage, rel="basis"), dict(work, rel="basis")]))
    put("alpha", "a-revise", record("work", "Revised", "quokka second draft", project="alpha", uid=work["uid"],
        expected=1))
    # The passage's first revision keeps its own pin, to the first revision of the work.
    put("alpha", "a-requote", record("passage", "Requoted", "quokka requote", project="alpha", uid=passage["uid"],
        expected=1, body={"locator": "p. 2"}, pins=[dict(work, revision=2, rel="quotes")]))
    put("alpha", "same", record("note", "Scoped", "quokka scoped"), True)
    put("alpha", "only-alpha", record("check", "Checked", "quokka check", body={"outcome": "pass"},
        pins=[dict(claim, rel="checks")]), True)
    note = put("beta", "b-note", record("note", "Beta", "narwhal note", project="beta"))
    put("beta", "same", record("note", "Scoped", "narwhal scoped", pins=[dict(note, rel="context")]), True)
    db = sqlite3.connect(library / "store.db", isolation_level=None)
    db.execute("pragma foreign_keys=on")
    db.execute("begin")
    db.execute("update project set title='Alpha, in full' where slug='alpha'")
    db.execute("insert into project values('empty','Nothing here yet')")
    db.executemany("insert into document values(?,?)", [(sha(d), len(d)) for d in (SHARED, OWN)])
    for slug, item, body, data in (("alpha", "Z1", "{}", SHARED), ("alpha", "Z2", "{}", OWN),
                                   ("alpha", "Z3", '{"url":"https://example.invalid/paper"}', None),
                                   ("beta", "Z1", '{"path":"../../outside"}', SHARED)):
        number = db.execute("insert into record(project,kind,origin,external) values(?,'work','zotero',?)",
                            (slug, item)).lastrowid
        db.execute("insert into revision values(?,1,?,?,?,'2020-01-02T03:04:05.678Z')",
                   (number, f"Import {item}", f"{'quokka' if slug == 'alpha' else 'narwhal'} import", body))
        if data:
            db.execute("insert into attachment values(?,?)", (number, sha(data)))
    db.execute("""insert into edge select a.id,1,'cites',b.id,1,'{"page": "7"}' from record a,record b
                  where a.project='alpha' and b.project='alpha' and a.external='Z1' and b.external='Z2'""")
    db.executemany("insert into imported values(?,?)", [("alpha", "print-a"), ("beta", "print-b")])
    db.execute("commit")
    db.close()
    (library / "documents").mkdir()
    for data in (SHARED, OWN):
        (library / "documents" / sha(data)).write_bytes(data)
    snap = tmp / "snap"
    assert tool("rkb-archive", "backup", library, snap).returncode == 0
    whole, original = content(library), look(snap)
    assert {type(r[0]) for r in whole["receipt"]} == {str, bytes}

    out = tmp / "out"
    done = tool("rkb-split", snap, out)
    assert done.returncode == 0 and done.stderr == "", done.stderr
    report = json.loads(done.stdout)
    assert report["domains"]["alpha"] == dict(imported=1, record=8, revision=10, document=2, attachment=2,
                                              edge=6, receipt=7)
    assert report["domains"]["empty"] == dict.fromkeys(report["domains"]["alpha"], 0)
    assert look(snap) == original and set(report["domains"]) == {"alpha", "beta", "empty"}

    # Files first, before anything else opens the new stores.
    members = {"alpha": {SHARED, OWN}, "beta": {SHARED}, "empty": set()}
    assert set(os.listdir(out)) == set(members)
    for path in (out, *out.rglob("*")):
        assert path.lstat().st_mode == (0o040700 if path.is_dir() else 0o100600) and not path.is_symlink(), path
    for slug, documents in members.items():
        store = out / slug
        assert set(os.listdir(store)) == {"store.db", "documents"}
        assert {p.name: p.read_bytes() for p in (store / "documents").iterdir()} == {sha(d): d for d in documents}
        raw = (store / "store.db").read_bytes()
        assert (b"quokka" in raw, b"narwhal" in raw) == (slug == "alpha", slug == "beta")
        assert exact(content(store)) == share(whole, slug), slug

    quotes = [e[:2] + e[3:] for e in content(out / "alpha")["edge"] if e[2] == "quotes"]
    assert quotes == [(2, 1, 1, 1, "{}"), (2, 2, 1, 2, "{}")]

    # The real CLI finds each store sound and gives the same answers as the library did.
    stale = 0
    for slug in members:
        store = out / slug
        health = ask(store, "doctor")[0]
        assert health["integrity"] == "ok" and health["documents"] == len(members[slug])
        assert ask(store, "projects") == [p for p in ask(library, "projects") if p["project"] == slug]
        assert ask(store, "list", slug, "-", "200") == ask(library, "list", slug, "-", "200")
        for uid in (r[1] for r in whole["record"] if r[2] == slug):
            for command in (("show", uid), ("history", uid), ("links", uid, "200")):
                answer = ask(store, *command)
                assert answer == ask(library, *command), command
                stale += command[0] == "links" and sum(link["stale"] for link in answer)
        for phrase in ("quokka", "narwhal", "first draft", "second draft"):
            hits, before = ({r["uid"] for r in ask(s, "search", slug, phrase, "-", "200")} for s in (store, library))
            assert hits == before
        assert ask(store, "search", slug, "first draft") == []
    assert stale
    print("PASS exact independent stores: rows, types, history, links, documents, search and an unchanged source")

    # Requests stored before the split still have their results, even once their records are edited.
    alpha, beta = out / "alpha", out / "beta"
    revised = record("work", "Edited", "quokka third draft", project="alpha", uid=work["uid"], expected=2)
    assert ask(alpha, "write", "a-again", data=revised) == [dict(uid=work["uid"], revision=3)]
    for key in [k for k in sent if len(k) == 3]:
        slug, request, scope = key
        kept = content(out / slug)
        assert ask(out / slug, *scope, "write", request, data=sent[key]) == [sent[(*key, "receipt")]]
        changed = json.dumps(dict(json.loads(sent[key]), text="something else"))
        code, _, err = run(out / slug, *scope, "write", request, data=changed)
        assert code == 1 and "request id reused with different data" in err
        assert content(out / slug) == kept
    # From here on the stores are independent, and so are unscoped request IDs.
    others = content(beta), content(out / "empty")
    ask(alpha, "write", "next", data=record("note", "New", "quokka later", project="alpha"))
    assert (content(beta), content(out / "empty")) == others
    alone = content(alpha)
    ask(beta, "write", "next", data=record("note", "New", "narwhal later", project="beta"))
    ask(out / "empty", "--project", "empty", "--allow-write", "write", "first", data=record("note", "First", "one"))
    # A retry sent to the wrong store is not recognized as one.
    assert ask(beta, "write", "a-work", data=odd) != [work]
    assert [p["project"] for p in ask(beta, "projects")] == ["alpha", "beta"]
    assert content(alpha) == alone and content(library) == whole and look(snap) == original
    for slug in members:
        ask(out / slug, "doctor")
    print("PASS replay after edits, conflicting reuse and independent later writes")

    bad, target = tmp / "bad", tmp / "target"

    def refused(message, source=bad, dest=target, cwd="/"):
        seen, names = look(bad) if bad.exists() else None, set(os.listdir(tmp))
        p = tool("rkb-split", source, dest, cwd=cwd)
        assert p.returncode == 1 and p.stdout == "" and message in p.stderr, (message, p.stderr)
        assert "quokka" not in p.stderr and "narwhal" not in p.stderr
        assert p.stderr.count("\n") == 1 and set(os.listdir(tmp)) == names
        assert (look(bad) if bad.exists() else None) == seen and look(snap) == original

    def spoiled(message, change):
        shutil.copytree(snap, bad)
        change(bad)
        refused(message)
        shutil.rmtree(bad)

    def reseal(root):
        db = sqlite3.connect(root / "store.db")
        documents = dict(db.execute("select digest,size from document"))
        db.close()
        (root / "manifest.json").write_text(json.dumps(
            {"schema": 1, "database": sha((root / "store.db").read_bytes()), "documents": documents}, sort_keys=True))

    def damaged(message, sql, change=lambda root: None):
        """Damage that the manifest does not show."""
        def both(root):
            db = sqlite3.connect(root / "store.db")
            triggers = db.execute("select name,sql from sqlite_master where type='trigger'").fetchall()
            db.executescript("".join(f"drop trigger {name};" for name, _ in triggers) + sql + ";"
                             + "".join(f"{text};" for _, text in triggers))
            db.close()
            change(root)
            reseal(root)
        spoiled(message, both)

    foreign = "(select min(id) from record where project='beta')"
    receipt = "receipt missing or not matching its revision"
    for message, sql in (
        ("rkb doctor failed", f"insert into edge select id,head,'context',{foreign},1,'{{}}' from record where external='Z2'"),
        ("rkb doctor failed", "update record set head=1 where head=2"),
        ("rkb doctor failed", "update record set project='beta' where external='Z2'"),
        ("rkb doctor failed", "update search set text='x' where rowid=1"),
        ("foreign key check", "delete from revision where id=1 and n=1"),
        ("foreign key check", f"delete from document where digest='{sha(OWN)}'"),
        ("foreign key check", "update receipt set n=9 where request='a-work'"),
        ("foreign key check", "delete from project where slug='beta'"),
        ("document mismatch", "update document set size=size+1"),
        (receipt, "delete from edge where rel='basis'"),
        (receipt, "update edge set dn=2 where rel='quotes'"),
        (receipt, f"update receipt set id={foreign} where request='a-work'"),
        (receipt, "update receipt set n=1 where request='a-revise'"),
        (receipt, "update receipt set payload=replace(payload,'quokka','wombat') where request='a-work'"),
        (receipt, "update receipt set payload=replace(payload,'1.2300','1.23') where request='a-work'"),
        (receipt, "update receipt set payload=json_set(payload,'$.expected',2) where request='a-revise'"),
        (receipt, "update receipt set payload=json_set(payload,'$.uid','other') where request='a-revise'"),
        (receipt, "update receipt set payload='not json' where request='a-work'"),
        (receipt, "delete from receipt where request='a-work'"),
        (receipt, "delete from receipt where request='a-revise'"),
        (receipt, "delete from receipt where cast(request as text)='5:alphaonly-alpha'"),
        (receipt, "insert into receipt select 'import','{}',id,1 from record where external='Z2'"),
        (receipt, "update receipt set payload=json_remove(payload,'$.pins') where request='a-claim'"),
        (receipt, "update receipt set payload=json_insert(payload,'$.pins[#]',json_extract(payload,'$.pins[0]'))"
                  " where request='a-claim'"),
        (receipt, "insert into edge values(2,1,'context',1,1,'{}')"),
        (receipt, "insert into edge values(2,1,'quotes',1,1,'{\"x\":1}')"),
        (receipt, "update edge set detail='{\"x\":1}' where rel='quotes'"),
        (receipt, "update receipt set payload=json_set(payload,'$.uid',(select uid from record where id=1),"
                  "'$.expected',0) where request='a-work'"),
        (receipt, "update receipt set payload=json_set(payload,'$.expected',0) where request='a-work'"),
        (receipt, "update receipt set payload=json_set(payload,'$.expected',1.0) where request='a-revise'"),
        (receipt, "update receipt set payload=json_set(payload,'$.extra',1) where request='a-work'"),
        (receipt, "update receipt set payload=replace(payload,'\"kind\"','\"kind\":\"work\",\"kind\"')"
                  " where request='a-work'"),
        (receipt, "update receipt set payload=payload||' ' where request='a-work'"),
        (receipt, "update receipt set request=request||char(0) where request='a-work'"),
        (receipt, "update receipt set payload=cast(payload as blob) where request='a-work'"),
        (receipt, "update receipt set request=cast(request as blob) where request='a-work'"),
        (receipt, "update receipt set request='only-alpha' where cast(request as text)='5:alphaonly-alpha'"),
        (receipt, "update receipt set request=cast('4:betaonly-alpha' as blob) where cast(request as text)='5:alphaonly-alpha'"),
        (receipt, "insert into receipt select 'twice',payload,id,n from receipt where request='a-work'"),
        ("SQLite error", "update project set title=cast(x'ff71756f6b6b61' as text) where slug='alpha'"),  # not UTF-8
        ("not the current schema", "create table extra(x)"),
        ("wrong application", "pragma application_id=1"),
        ("wrong version", "pragma user_version=2"),
        ("differ only in case", "insert into project values('Alpha','x')"),
        *(("not a safe directory name", f"insert into project values('{slug}','x')")
          for slug in ("../up", "a/b", "/abs", ".", "..", ".hidden", "-flag", "two words", "caf\u00e9", "", "x" * 101)),
    ):
        damaged(message, sql)
    damaged("do not add up", f"insert into document values('{sha(b'')}',0)",
            lambda root: (root / "documents" / sha(b"")).touch())
    print("PASS refused damage: links, pins, history, documents, receipts, schema and unsafe names")

    def linked(name, link):
        def change(root):
            shutil.move(root / name, tmp / "moved")
            link(tmp / "moved", root / name)
        return change

    def soft(old, new):
        new.symlink_to(old)

    paper = f"documents/{sha(SHARED)}"
    journal = "unexpected journal"
    for message, change in (
        *((journal, lambda r, s=s: (r / f"store.db{s}").touch()) for s in ("-wal", "-shm", "-journal")),
        ("linked", linked("store.db", soft)), ("linked", linked("store.db", os.link)),
        ("linked", linked("manifest.json", soft)), ("linked", linked("documents", soft)),
        ("linked", linked(paper, soft)), ("linked", linked(paper, os.link)),
        ("", lambda r: (r / "store.db").unlink()), ("", lambda r: (r / paper).unlink()),
        ("document mismatch", lambda r: (r / paper).write_bytes(b"corrupt")),
        ("unlisted document", lambda r: (r / "documents" / "stray").touch()),
        ("files of a snapshot", lambda r: (r / "stray").touch()),
        ("files of a snapshot", lambda r: (r / "manifest.json").unlink()),
        ("snapshot mismatch", lambda r: (r / "manifest.json").write_text("{}")),
        ("as backup writes it", lambda r: (r / "manifest.json").write_text(
            (r / "manifest.json").read_text().replace('"schema": 1', '"schema": 1, "schema": 1'))),
        ("as backup writes it", lambda r: (r / "manifest.json").write_text(
            (r / "manifest.json").read_text().replace('"schema": 1', '"schema": true'))),
        ("damaged snapshot", lambda r: (r / "manifest.json").write_text("[" * 200_000)),
        ("damaged snapshot", lambda r: (r / "manifest.json").write_bytes(b"\xff")),
        ("snapshot mismatch", lambda r: os.truncate(r / "store.db", 8192)),
    ):
        spoiled(message, change)
        moved = tmp / "moved"
        shutil.rmtree(moved) if moved.is_dir() else moved.unlink(missing_ok=True)

    link = tmp / "link"
    link.symlink_to(snap)
    refused("missing or linked store", link)
    refused("", tmp / "none")
    refused("files of a snapshot", library)
    ask(tmp / "bare", "init")
    assert tool("rkb-archive", "backup", tmp / "bare", tmp / "bare-snap").returncode == 0
    refused("no projects", tmp / "bare-snap")
    loop = tmp / "loop"
    loop.symlink_to(loop)
    refused("", loop / "snap")
    refused("", snap, loop / "new")
    (tmp / "alone").mkdir()
    shutil.copyfile(tmp / "bin" / "rkb-split", tmp / "alone" / "rkb-split")
    p = tool("../alone/rkb-split", snap, target)
    assert (p.returncode, p.stderr) == (1, "rkb-split: needs rkb-archive beside it\n") and not target.exists()
    shutil.copyfile(tmp / "bin" / "rkb-archive", tmp / "alone" / "rkb-archive")
    p = tool("../alone/rkb-split", snap, target)
    assert p.returncode == 1 and p.stderr.count("\n") == 1 and not target.exists()
    refused("destination must be new", snap, snap)
    refused("destination inside source", snap, snap / "documents" / "new")
    refused("destination inside source", ".", "new", cwd=snap)
    refused("", snap, tmp / "none" / "new")
    refused("rkb-split SNAPSHOT NEW_DIRECTORY", "", target)
    refused("rkb-split SNAPSHOT NEW_DIRECTORY", snap, "")
    (tmp / "taken").mkdir()
    (tmp / "file").write_text("kept")
    for dest in (tmp / "taken", tmp / "file", link, out):
        refused("destination must be new", snap, dest)
    assert os.listdir(tmp / "taken") == [] and (tmp / "file").read_text() == "kept"

    # A failure after the result is in place is told apart, and leaves the complete result.
    with open("/dev/full", "w") as device:
        p = tool("rkb-split", snap, tmp / "unconfirmed", stdout=device)
    assert p.returncode == 3 and p.stderr.count("\n") == 1 and "complete result in place" in p.stderr, p.stderr
    for slug in members:
        assert exact(content(tmp / "unconfirmed" / slug)) == share(whole, slug)

    # Failures in the middle of a run leave nothing, and replace nothing that has appeared.
    module = types.ModuleType("rkb_split")
    module.__file__ = str(tmp / "bin" / "rkb-split")
    importlib.machinery.SourceFileLoader("rkb_split", module.__file__).exec_module(module)
    fill, publish = module.fill, module.archive.publish

    def full(source, new, slug):
        fill(source, new, slug)
        if slug == "beta":
            raise OSError("disk full")

    def lossy(source, new, slug):
        fill(source, new, slug)
        new.execute("delete from receipt")

    def misrouted(source, new, slug):
        fill(source, new, slug)
        if slug == "beta":
            new.execute("insert into document values(?,?)", (sha(OWN), len(OWN)))

    def touched(source, new, slug):
        fill(source, new, slug)
        os.utime(bad / "manifest.json")

    def late(stage, dest):
        if dest == target:  # not the private copy, which is put in place in the same way
            assert set(os.listdir(stage)) == set(members)
            dest.mkdir()
        publish(stage, dest)

    shutil.copytree(snap, bad)
    for message, wrong_fill, wrong_publish in (
        ("disk full", full, publish), ("does not match the source", lossy, publish),
        ("does not match the source", misrouted, publish), ("source changed", touched, publish),
        ("destination must be new", fill, late),
    ):
        module.fill, module.archive.publish = wrong_fill, wrong_publish
        names = set(os.listdir(tmp))
        try:
            module.split(bad, target)
        except (ValueError, OSError) as err:
            assert message in str(err), err
        else:
            raise AssertionError(message)
        assert set(os.listdir(tmp)) - names == ({"target"} if wrong_publish is late else set())
    assert os.listdir(target) == [] and not (tmp / "ambient").exists()
    print("PASS refused files, links, journals, paths and late failures, without output or overwrite")
