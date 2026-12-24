"""Run with python3 -I -B tests/check.py /absolute/path/to/rkb."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

exe = str(Path(sys.argv[1]).resolve())


def call(*args, data=None, ok=True):
    p = subprocess.run([exe, "--store", str(store), *args], capture_output=True,
                       input=json.dumps(data), text=True, timeout=10)
    if ok:
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)
    assert p.returncode != 0


with tempfile.TemporaryDirectory() as tmp:
    store = Path(tmp) / "db"
    call("init")
    call("init", ok=False)
    first = dict(kind="work", project="demo", title="Calibrator's report", text="alpha particles")
    old = call("write", "1", data=first)[0]
    assert call("write", "1", data=first) == [old]
    call("write", "1", data=dict(first, text="oops"), ok=False)
    passage = dict(first, kind="passage", pins=[dict(old, rel="quotes")])
    call("write", "2", data=passage, ok=False)
    quote = call("write", "2", data=dict(passage, body={"locator": "p. 9"}))[0]
    claim = dict(first, kind="claim", pins=[dict(quote, rel="basis")])
    c = call("write", "3", data=claim)[0]
    call("write", "4", data=dict(first, kind="check", pins=[dict(c, rel="checks")],
                                  body={"outcome": "pass"}))
    call("write", "5", data=dict(claim, project="separate"), ok=False)
    call("write", "6", data=dict(first, kind="claim"), ok=False)
    assert len(call("search", "demo", "particles")) == 4
    assert len(call("links", quote["uid"])) == 2
    assert call("search", "demo' OR 1=1 --", "particles") == []
    assert call("list", "demo", "work", "1")[0]["uid"] == old["uid"]
    update = dict(first, expected=1, uid=old["uid"], text="revised measurement")

    def race(i):
        p = subprocess.run([exe, "--store", str(store), "write", str(100+i)],
                           input=json.dumps(update), text=True, capture_output=True)
        return p.returncode, p.stderr

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(race, range(4)))
    assert sum(code == 0 for code, _ in results) == 1, results
    assert all(not code or "CONFLICT" in err for code, err in results)
    assert call("links", quote["uid"])[1]["stale"]
    assert len(call("history", old["uid"])) == 2
    assert call("show", old["uid"], "1")[0]["text"] == first["text"]
    assert not call("search", "demo", "particles", "work")
    assert call("search", "demo", "revised", "work")
    call("write", "bad", data=dict(first, text="bad\0text"), ok=False)
    db = sqlite3.connect(store / "store.db")
    assert db.execute("select count(*) from project").fetchone() == (1,)
    db.close()
    assert call("doctor")[0]["records"] == 4
    # Input that must be refused without leaving a trace.
    ref = dict(old, revision=2, rel="context")
    note = dict(first, kind="note")
    refused = [
        "", "[]", "{", '{"kind":"note","kind":"note"}',
        *(json.dumps(x) for x in (
            dict(note, extra=1), dict(note, kind="other"), dict(note, project=" demo"),
            dict(note, project="demo\n"), dict(note, project="de\tmo"), dict(note, project="x" * 101),
            dict(note, title="\n"), dict(note, text=" \n\t"), dict(note, title="\ud800"),
            dict(note, text="\udc00\ud800"), dict(note, body={"a\0b": 1}), dict(note, body={"\ud800": 1}),
            dict(note, body={"a": ["\0"]}), dict(note, body=[]), dict(note, uid=old["uid"]),
            dict(note, pins=[json.dumps(ref)]), dict(note, pins=[dict(ref, note="dropped")]),
            dict(note, pins=[dict(ref, revision=1)]), dict(note, pins=[dict(ref, revision=2.0)]),
            dict(note, pins=[dict(ref, rel="quotes")]), dict(note, pins=[dict(ref, uid="0" * 32)]),
            dict(note, pins=[ref, ref]), dict(note, pins=[dict(ref, uid=None)]),
            dict(passage, pins=[dict(ref, rel="quotes")], body={"locator": False}),
            dict(passage, pins=[dict(ref, rel="quotes")], body={"locator": "\n"}),
            dict(update, expected=2, pins=[dict(ref, revision=3)]),
        )),
    ]

    def raw(request, text):
        return subprocess.run([exe, "--store", str(store), "write", request], input=text,
                              text=True, capture_output=True, timeout=30)

    def dump():
        conn = sqlite3.connect(store / "store.db")
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    state = dump()
    for i, text in enumerate(refused):
        assert raw(f"refused-{i}", text).returncode == 1, text
    assert raw("large", " " * 1_048_577).returncode == 1
    assert raw("", json.dumps(note)).returncode == 1
    assert dump() == state

    # Valid escapes survive, and concurrent retries of one request store one record.
    pair = json.dumps(dict(note, title="\U0001f9ea \\ud800", body={"\U0001f9ea": "\u00e9"}, pins=[ref]))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        replies = {(p.returncode, p.stdout) for p in pool.map(lambda _: raw("same", pair), range(4))}
    assert len(replies) == 1 and replies.pop()[0] == 0
    uid = json.loads(raw("same", pair).stdout)[0]["uid"]
    shown = call("show", uid)[0]
    assert shown["title"] == "\U0001f9ea \\ud800" and shown["body"] == {"\U0001f9ea": "\u00e9"}
    link = call("links", uid)[0]
    assert (link["direction"], link["revision"], link["own_revision"], link["stale"]) == ("out", 2, 1, False)
    elsewhere = call("write", "elsewhere", data=dict(note, project="separate", text="particles apart"))[0]
    assert {x["project"] for x in call("projects")} == {"demo", "separate"}
    assert len(call("search", "separate", "particles")) == 1
    assert "separate" not in json.dumps(call("list", "demo", "-"))
    call("write", "cross", data=dict(note, project="separate", pins=[ref]), ok=False)
    call("write", "moved", data=dict(update, expected=2, project="separate"), ok=False)

    # Imported records can be cited but never revised; stored history cannot be edited.
    db = sqlite3.connect(store / "store.db", isolation_level=None)
    db.execute("pragma foreign_keys=on")
    db.execute("begin")
    db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero','item-1')")
    db.execute("insert into revision(id,n,title,text,body) values(last_insert_rowid(),1,'Imported','original','{}')")
    db.execute("commit")
    imported = db.execute("select uid from record where external='item-1'").fetchone()[0]
    p = raw("import-edit", json.dumps(dict(first, uid=imported, expected=1)))
    assert p.returncode == 1 and "CONFLICT" in p.stderr
    call("write", "import-note", data=dict(note, pins=[dict(uid=imported, revision=1, rel="context")]))
    for sql in ("update record set head=head+1 where origin='zotero'", "update revision set text='x'",
                "delete from revision", "update edge set rel='x'", "delete from edge",
                "insert into revision(id,n,title,text,body) select id,3,'x','x','{}' from record limit 1"):
        try:
            db.execute(sql)
        except sqlite3.IntegrityError:
            continue
        raise AssertionError(sql)

    # A writer that dies mid-transaction leaves nothing behind.
    before = call("doctor")
    subprocess.run([sys.executable, "-I", "-c", "import os,sqlite3,sys;c=sqlite3.connect(sys.argv[1]);"
                    "c.execute(\"insert into project values('lost','lost')\");os._exit(9)",
                    str(store / "store.db")])
    assert call("doctor") == before and len(call("projects")) == 2
    # A locked store fails cleanly and the same request can be retried.
    db.execute("begin immediate")
    assert raw("retry", json.dumps(note)).returncode == 1
    db.execute("rollback")
    assert raw("retry", json.dumps(note)).returncode == 0
    db.close()

    # Doctor finds damage that leaves the file readable.
    def damaged(sql=None):
        copy = Path(tmp) / "damaged"
        shutil.copytree(store, copy)
        conn = sqlite3.connect(copy / "store.db")
        for (name,) in conn.execute("select name from sqlite_master where type='trigger'").fetchall():
            conn.execute(f"drop trigger {name}")
        if sql:
            conn.execute(sql)
        conn.commit()
        conn.close()
        code = subprocess.run([exe, "--store", str(copy), "doctor"], capture_output=True).returncode
        seen = subprocess.run([exe, "--store", str(copy), "links", old["uid"]], capture_output=True, text=True)
        assert elsewhere["uid"] not in seen.stdout
        shutil.rmtree(copy)
        return code

    crossed = "insert into edge(src,sn,rel,dst,dn) select a.id,1,'context',b.id,1 from record a,record b where a.id=1 and b.project='separate'"
    assert damaged() == 0
    for sql in (crossed, "update record set head=1 where head=2", "delete from revision where n=1 and id=1",
                "update record set project='separate' where id=1", "delete from search where rowid=1",
                "update search set text='x' where rowid=1", "delete from search_data where id>10",
                "update revision set text='x' where id=1 and n=2"):
        assert damaged(sql) == 1, sql

    # Only a real store.db inside a real directory is opened.
    def refuses(path):
        return subprocess.run([exe, "--store", str(path), "stats"], capture_output=True, cwd=tmp).returncode == 1

    link = Path(tmp) / "link"
    link.symlink_to(store)
    odd = Path(tmp) / "odd"
    odd.mkdir()
    for path in (link, f"{link}/", f"file:{store}/store.db?immutable=1&x=", "", Path(tmp) / "none", odd):
        assert refuses(path), path
    (odd / "store.db").symlink_to(store / "store.db")
    assert refuses(odd)
    (odd / "store.db").unlink()
    shutil.copyfile(store / "store.db", Path(tmp) / "copy.db")
    os.link(Path(tmp) / "copy.db", odd / "store.db")
    assert refuses(odd)
    (odd / "store.db").unlink()
    os.mkfifo(odd / "store.db")
    assert refuses(odd)
    print("PASS refused input, escapes, imports, crash and lock recovery, doctor and store paths")
    print("PASS revisions, retries, FTS, graph pins, rollback, project boundaries, stale links and concurrent writers")

    scripts = Path(__file__).resolve().parent.parent / "tools"
    for tool in ("rkb-mcp", "rkb-archive"):
        shutil.copyfile(scripts / tool, Path(tmp) / tool)
    shutil.copy(exe, Path(tmp) / "rkb")
    env = dict(os.environ, RKB_HOME=str(store))
    batch = [
        ("initialize", {"protocolVersion": "2025-06-18"}),
        ("tools/list", {}),
        ("tools/call", {"name": "rkb_search", "arguments": {"project": "demo", "phrase": "revised"}}),
        ("tools/call", {"name": "rkb_write", "arguments": {}}),
        ("tools/call", {"name": "rkb_show", "arguments": {"uid": old["uid"], "path": "other"}}),
        ("tools/call", {"name": "rkb_list", "arguments": {"project": "demo", "limit": 0}}),
        ("tools/call", {"name": "rkb_doctor", "arguments": {}}),
        ("tools/call", {"name": "write", "arguments": {}}),
        ("tools/call", {"name": "rkb_show", "arguments": {"uid": "--store"}}),
        ("tools/call", {"name": "rkb_projects", "arguments": ["--store", "other"]}),
        ("tools/call", {"name": "rkb_search", "arguments": {"project": "demo", "phrase": "\ud800"}}),
        ("resources/read", {"uri": "file:///etc/hostname"}),
    ]
    state = dump()
    wire = "\n".join(json.dumps(dict(id=i, jsonrpc="2.0", method=m, params=p))
                     for i, (m,p) in enumerate(batch))
    p = subprocess.run([sys.executable, "-I", "-S", str(Path(tmp) / "rkb-mcp")], env=env,
                       capture_output=True, input=wire+"\n", text=True, check=True)
    results = [json.loads(s) for s in p.stdout.splitlines()]
    assert len(results)==len(batch) and dump()==state
    assert len(results[1]["result"]["tools"])==5
    assert old["uid"] in results[2]["result"]["content"][0]["text"]
    assert all("error" in x for x in results[3:])
    print("PASS MCP handshake, discovery, read and refusal of write, path and invalid limit")

    def archive(mode, source, target, ok=True):
        p = subprocess.run([sys.executable, "-I", "-S", str(Path(tmp) / "rkb-archive"),
                            mode, str(source), str(target)], capture_output=True, text=True)
        assert (p.returncode == 0) == ok, p.stderr

    data = b"synthetic document"
    key = hashlib.sha256(data).hexdigest()
    (store / "documents").mkdir()
    (store / "documents" / key).write_bytes(data)
    db = sqlite3.connect(store / "store.db")
    db.execute("insert into document values(?,?)", (key, len(data)))
    db.commit()
    db.close()
    snap = Path(tmp) / "backup"
    restored = Path(tmp) / "restored"
    bad = Path(tmp) / "bad"
    # Keep a connection open so committed rows are still in the write-ahead log.
    live = sqlite3.connect(store / "store.db")
    live.execute("select count(*) from record").fetchone()
    call("write", "in-wal", data=dict(note, text="only in the log"))
    assert (store / "store.db-wal").stat().st_size
    archive("backup", store, snap)
    archive("backup", store, snap, False)
    archive("backup", store, store / "inside", False)
    live.close()
    archive("restore", snap, restored)
    archive("restore", snap, restored, False)
    before = call("doctor")
    original, store = store, restored
    assert call("doctor") == before
    assert call("search", "demo", "only in the log")
    assert (restored / "documents" / key).read_bytes() == data
    assert {p.name for p in snap.iterdir()} == {"store.db", "documents", "manifest.json"}

    def spoiled(mode, change):
        copy = Path(tmp) / "spoiled"
        shutil.copytree(snap if mode == "restore" else original, copy)
        change(copy)
        archive(mode, copy, bad, False)
        assert not bad.exists()
        shutil.rmtree(copy)

    def linked(name, hard=False):
        def change(root):
            shutil.move(root / name, Path(tmp) / "moved")
            if hard:
                os.link(Path(tmp) / "moved", root / name)
            else:
                (root / name).symlink_to(Path(tmp) / "moved")
        return change

    def flip(root):
        with (root / "store.db").open("r+b") as f:
            f.seek(4096)  # the header of the second page
            f.write(b"\xff" * 64)

    doc = f"documents/{key}"
    for mode in ("backup", "restore"):
        for change in (lambda r: (r / doc).write_bytes(b"corrupt"), lambda r: (r / doc).unlink(),
                       lambda r: (r / "store.db").unlink(), lambda r: (r / "store.db").write_bytes(b"x" * 9000),
                       lambda r: (r / "store.db-journal").symlink_to("elsewhere"), flip,
                       linked("store.db"), linked("store.db", True), linked(doc), linked(doc, True),
                       linked("documents")):
            spoiled(mode, change)
            moved = Path(tmp) / "moved"
            shutil.rmtree(moved) if moved.is_dir() else moved.unlink(missing_ok=True)
    for name in ("store.db-wal", "store.db-shm", "store.db-journal"):
        spoiled("restore", lambda r: (r / name).touch())
    for text in ("", "[]", "{}"):
        spoiled("restore", lambda r: (r / "manifest.json").write_text(text))
    spoiled("restore", lambda r: (r / "manifest.json").unlink())
    link.unlink()
    link.symlink_to(snap)
    archive("restore", link, bad, False)
    parent = Path(tmp) / "parent"
    parent.symlink_to(tmp)
    archive("restore", parent / "backup", parent / "again")
    assert (Path(tmp) / "again" / "store.db").is_file()
    dangling = Path(tmp) / "dangling"
    dangling.symlink_to("nowhere")
    archive("restore", snap, dangling, False)
    assert not bad.exists() and not list(Path(tmp).glob("tmp*"))
    print("PASS live backup, fresh restore, overwrite refusal, links, missing and corrupt content")
