"""Run with python3 -I -B tests/papers_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue.

PDFs and bibliographies from end to end, through rkb-mcp and rkb-bib, directly and through the real queue. All papers,
people and identifiers here are invented.
"""
import base64
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile

PATIENCE = 40
FAILED = "Local query failed."
UNKNOWN = "Local write failed or its outcome is unknown. Retry with the same request_id and record."
CONFLICT = "CONFLICT: stale revision, imported record or unknown id"
rkb, queue = (str(Path(p).resolve()) for p in sys.argv[1:3])
tools = Path(__file__).resolve().parent.parent / "tools"


def paper(text, size=0):
    """A small but real PDF with one page."""
    stream = b"BT /F1 12 Tf 72 720 Td (" + text.encode() + b") Tj ET" + b" " * size
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
               b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    data, places = b"%PDF-1.4\n", []
    for i, body in enumerate(objects, 1):
        places.append(len(data))
        data += b"%d 0 obj%s endobj\n" % (i, body)
    table = b"".join(b"%010d 00000 n \n" % x for x in places)
    return data + b"xref\n0 6\n0000000000 65535 f \n" + table + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % len(data)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def cli(*args, data=None, ok=True, home=None):
    p = subprocess.run([rkb, "--store", str(home or store), *args], input=data, capture_output=True, timeout=PATIENCE)
    assert (p.returncode == 0) == ok, p.stderr
    return json.loads(p.stdout) if ok else p.stderr.decode()


def line(stream):
    assert select.select([stream], [], [], PATIENCE)[0], "no answer"
    return stream.readline()


class Server:
    def __init__(self, *args, home=None):
        env = {"PATH": os.defpath, "RKB_HOME": str(home or store)}
        self.process = subprocess.Popen([sys.executable, "-I", "-S", "-B", str(tmp / "bin" / "rkb-mcp"), *args], env=env,
                                        cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        servers.append(self)

    def ask(self, method, params):
        self.process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode() + b"\n")
        self.process.stdin.flush()
        reply = json.loads(line(self.process.stdout))
        return reply.get("result", reply.get("error"))

    def raw(self, name, /, **arguments):
        return self.ask("tools/call", dict(name="rkb_" + name, arguments=arguments))

    def call(self, name, /, **arguments):
        """The rows of a result, the text of an error, or the code of a protocol error."""
        reply = self.raw(name, **arguments)
        if "code" in reply:
            return reply["code"]
        text = reply["content"][0]["text"]
        return text if reply.get("isError") else json.loads(text)

    def bib(self, find="-", slug="demo", **page):
        return self.call("bib", project=slug, find=find, **page)

    def one(self, find, slug="demo"):
        (row,) = self.bib(find, slug)
        return row


def scoped(slug, *, write=True, socket=False, home=None):
    args = ["--project", slug, *(["--allow-write"] if write else [])]
    return Server(*(["--socket", str(run / "queue.sock")] if socket else []), *args, home=home)


class Queue:
    def __init__(self, store, *extra):
        self.process = subprocess.Popen(
            [queue, "--store", str(store), "--socket-dir", str(run), "--peer-uid", str(os.getuid()), "--write", "demo",
             "--write", "other", "--read", "shelf", *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert line(self.process.stdout) == b"ready, every project is held\n"
        for slug in ("demo", "other", "shelf"):
            self.tell("open " + slug, "open " + slug)

    def tell(self, command, answer=None):
        self.process.stdin.write(command.encode() + b"\n")
        self.process.stdin.flush()
        said = line(self.process.stdout).decode().strip()
        assert answer is None or said == answer, said
        return said

    def hold(self, slug):
        while self.tell("hold " + slug) != "drained " + slug:
            pass

    def stop(self):
        self.tell("stop", "stopped")
        assert self.process.wait(PATIENCE) == 0


def content(home):
    db = sqlite3.connect(home / "store.db")
    try:
        return list(db.iterdump())
    finally:
        db.close()


def balanced(text):
    """Whether braces match as BibTeX counts them, which a backslash does not change."""
    depth = 0
    for c in text:
        depth += (c == "{") - (c == "}")
        if depth < 0:
            return False
    return depth == 0


def saved(home):
    folder = home / "documents"
    return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.exists() else {}


def fetch(server, uid):
    reply = server.raw("pdf", uid=uid)
    (row,), resource = json.loads(reply["content"][0]["text"]), reply["content"][1]["resource"]
    data = base64.b64decode(resource["blob"], validate=True)
    assert resource["mimeType"] == "application/pdf" and row == dict(uid=uid, sha256=sha(data), size=len(data))
    return data


def person(family, given):
    return dict(family=family, given=given)


ALPHA = paper("Invented alpha result")
LARGE = paper("Invented large scan", 1_400_000)
ENTRY = {"type": "article-journal", "title": "Drift of an invented detector", "author": [
             person("Zeta", "Ann"), person("Alpha", "Bo"), {"literal": "The Synthetic and Imaginary Group"}],
         "issued": {"date-parts": [[2021, 4]]}, "container-title": "Journal of Made-up Results", "volume": "7",
         "issue": "2", "page": "11-19", "DOI": "10.5555/demo.1", "URL": "https://example.invalid/demo-1",
         "citation-key": "zeta2021drift", "abstract": "Quokka calibration, 100% invented."}
os.umask(0o077)
with tempfile.TemporaryDirectory() as name:
    tmp = Path(name).resolve()
    store, run, servers = tmp / "store", tmp / "run", []
    (tmp / "bin").mkdir()
    for tool in ("rkb-mcp", "rkb-archive", "rkb-split", "rkb-bib"):
        shutil.copyfile(tools / tool, tmp / "bin" / tool)
        (tmp / "bin" / tool).chmod(0o700)
    shutil.copy(rkb, tmp / "bin" / "rkb")
    cli("init")
    for slug in ("demo", "other", "shelf"):
        cli("write", "seed-" + slug, data=json.dumps(dict(project=slug, kind="question", title="seed", text="seed")).encode())
    # A library as an earlier version left it: an imported work with details of its own, one with a PDF, and a plain work.
    db = sqlite3.connect(store / "store.db", isolation_level=None)
    db.execute("pragma foreign_keys=on")
    db.execute("begin")
    OLD = paper("Imported with its import")
    db.execute("insert into document values(?,?)", (sha(OLD), len(OLD)))
    for item, title, body in (("Z1", "An imported report", {"DOI": "https://doi.org/10.5555/IMPORTED", "creators": ["x"]}),
                              ("Z2", "Imported with a file", {"DOI": "none known"})):
        number = db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero',?)",
                            (item,)).lastrowid
        db.execute("insert into revision values(?,1,?,?,?,'2020-01-02T03:04:05.678Z')",
                   (number, title, "Wombat import", json.dumps(body)))
    db.execute("insert into attachment values(?,?)", (number, sha(OLD)))
    db.execute("insert into imported values('demo','print')")
    db.execute("commit")
    imported = "select r.*,v.*,a.digest from record r join revision v using(id) left join attachment a using(id) where origin='zotero'"
    history = db.execute(imported).fetchall()
    db.close()
    (store / "documents").mkdir()
    (store / "documents" / sha(OLD)).write_bytes(OLD)
    plain = cli("--project", "demo", "--allow-write", "write", "plain", data=json.dumps(
        dict(kind="work", title="Plain work", text="Kept words", body={"kept": 1})).encode())[0]
    inbox = store / "inbox" / "demo"
    inbox.mkdir(parents=True)
    (store / "inbox" / "other").mkdir()

    # The whole workflow through the queue, with each step sent twice.
    service = Queue(store)
    author, reader = scoped("demo", socket=True), scoped("demo", write=False, socket=True)
    other = scoped("other", socket=True)

    def twice(name, server=None, /, **arguments):
        first = (server or author).call(name, **arguments)
        assert type(first) is list and (server or author).call(name, **arguments) == first, first
        return first[0]

    assert author.call("inbox") == []
    (inbox / "alpha.pdf").write_bytes(ALPHA)
    (waiting,) = author.call("inbox")
    assert waiting == dict(name="alpha.pdf", size=len(ALPHA), sha256=sha(ALPHA), problem=None, work_count=0, works=[])
    work = twice("cite", request_id="cite-1", entry=ENTRY)
    note = twice("attach", request_id="pdf-1", work=work, name="alpha.pdf", sha256=sha(ALPHA))
    row = reader.one("10.5555/DEMO.1")
    assert row == dict(uid=work["uid"], revision=1, origin="local", key="zeta2021drift", entry=work, csl=ENTRY,
                       pdf_count=1, pdfs=[dict(uid=note["uid"], title="alpha.pdf", sha256=sha(ALPHA), size=len(ALPHA))])
    assert [a.get("family") for a in row["csl"]["author"]] == ["Zeta", "Alpha", None]
    for find in (work["uid"], "zeta2021drift", "https://doi.org/10.5555/demo.1", "quokka calibration", "Alpha, Bo", "doi:10.5555/demo.1"):
        assert reader.bib(find) == [row], find
    assert reader.bib("nothing like it") == [] and reader.call("search", project="demo", phrase="Made-up Results")
    assert fetch(reader, note["uid"]) == ALPHA and saved(store)[sha(ALPHA)] == ALPHA
    assert author.call("inbox")[0]["works"] == [work["uid"]]
    (link,) = [x for x in reader.call("links", uid=work["uid"]) if x["uid"] == note["uid"]]
    assert (link["direction"], link["relation"], link["stale"]) == ("in", "context", 0)
    assert reader.call("show", uid=note["uid"])[0]["document"] == sha(ALPHA)
    # The original stays in the inbox. Once it is gone, a retry and a second work still find the stored copy.
    assert (inbox / "alpha.pdf").read_bytes() == ALPHA
    (inbox / "alpha.pdf").unlink()
    assert author.call("attach", request_id="pdf-1", work=work, name="alpha.pdf", sha256=sha(ALPHA)) == [note]
    second = twice("cite", request_id="cite-2", entry=dict(title="A companion", DOI="10.5555/demo.2"))
    twice("attach", request_id="pdf-2", work=second, name="alpha.pdf", sha256=sha(ALPHA))
    assert author.call("attach", request_id="pdf-3", work=work, name="alpha.pdf", sha256=sha(ALPHA)) == (
        "PDF is already attached to this work")
    assert sorted(saved(store)) == sorted([sha(ALPHA), sha(OLD)])
    # More than one part, and a PDF that the import brought.
    (inbox / "large.pdf").write_bytes(LARGE)
    big = twice("attach", request_id="pdf-4", work=second, name="large.pdf", sha256=sha(LARGE))
    assert fetch(reader, big["uid"]) == LARGE and len(reader.one("10.5555/demo.2")["pdfs"]) == 2
    assert fetch(reader, reader.one("Imported with a file")["uid"]) == OLD
    print("PASS ingestion: inbox, attachment, retries, deduplication, discovery and retrieval through the queue")

    # Edits keep the work's identity, its PDF and its history.
    edited = dict(ENTRY, title="Drift of an invented detector, corrected", issued={"date-parts": [["2022", "5", "1"]]})
    changed = twice("cite", request_id="edit-1", entry=edited, uid=work["uid"], expected=1)
    assert changed == dict(work, revision=2)
    assert author.call("cite", request_id="edit-2", entry=edited, uid=work["uid"], expected=1) == CONFLICT
    row = reader.one("zeta2021drift")
    assert row["entry"] == changed and row["csl"]["issued"] == {"date-parts": [[2022, 5, 1]]} and len(row["pdfs"]) == 1
    assert author.call("attach", request_id="stale", work=work, name="alpha.pdf", sha256=sha(ALPHA)) == "invalid or stale pin"

    def refused(entry, text, **more):
        assert author.call("cite", request_id="refused", entry=entry, **more) == text, entry

    # Duplicates are named, with what differs.
    refused(dict(title="Something else", DOI="HTTPS://DX.DOI.ORG/10.5555/Demo.1", publisher="P"),
            f"DUPLICATE DOI: {work['uid']}; conflicting: title")
    refused(dict(title="New", **{"citation-key": "Zeta2021Drift"}),
            f"DUPLICATE citation key: {work['uid']}; conflicting: title, citation-key")
    refused(dict(title="A  Companion!", author=[person("Q", "R")]), f"DUPLICATE title: {second['uid']}; conflicting: title; missing there: author")
    refused(dict(title="An imported report", DOI="10.5555/imported"),
            f"DUPLICATE DOI: {reader.one('10.5555/imported')['uid']}; conflicting: DOI")
    # Different DOIs or years are different works, and so are those that somebody has told apart.
    assert twice("cite", request_id="c-1", entry=dict(title="A companion", DOI="10.5555/demo.3"))
    caf = twice("cite", request_id="c-2", entry=dict(title="Caf\u00e9 notes", issued={"raw": "1999"}))
    assert twice("cite", request_id="c-3", entry=dict(title="Caf\u00e9 notes", issued={"literal": "2001-02"}))
    refused(dict(title="Cafe\u0301 notes"), f"DUPLICATE title: {min(x['uid'] for x in reader.bib('notes'))}")
    apart = twice("cite", request_id="c-4", entry=dict(title="Cafe\u0301 notes"),
                  distinct_from=[x["uid"] for x in reader.bib("notes")])
    assert twice("cite", request_id="c-5", entry=dict(title="Caf\u00e9 notes", issued={"raw": "1999"}, volume=3), uid=caf["uid"],
                 expected=1)["revision"] == 2
    for bad, why in (
            ({}, "title is required"), (dict(title=" "), "title is required"), (dict(title=["x"]), "title must be text"),
            (dict(title="x", DOI="11.1/x"), "DOI is not valid"), (dict(title="x", DOI="see 10.5555/x"), "DOI is not valid"),
            (dict(title="x", URL="file:///etc/hostname"), "URL must be an http or https link"),
            (dict(title="x", author="A. Body"), "author must be a list of {family, given} or {literal}, all text"),
            (dict(title="x", author=[{"given": "A"}]), "author must be a list of {family, given} or {literal}, all text"),
            *((dict(title="x", author=[{"family": "A", k: 42}]), "author must be a list of {family, given} or {literal}, all text")
              for k in ("given", "suffix", "dropping-particle", "non-dropping-particle")),
            (dict(title="x", volume=["1"]), "volume must be text or a number"),
            (dict(title="x", **{"citation-key": "RKB-" + second["uid"]}),
             "citation-key is of the form that exports give to works without one"),
            (dict(title="x", issued={"date-parts": [["soon"]]}), "issued needs whole numbers in date-parts"),
            (dict(title="x", issued={"date-parts": [[2020, 40]]}), "issued has an impossible date"),
            (dict(title="x", type="No Type"), "type is not a CSL type"),
            (dict(title="x", **{"citation-key": "a b"}), "citation-key may only have ASCII letters, digits and _:.+/@!?*&;|-")):
        refused(bad, "Invalid entry: " + why)
    refused(dict(title="x", note="a\0b"), "invalid JSON")
    for extra in (dict(path="/etc/hostname"), dict(uid=work["uid"]), dict(distinct_from=["x"]),
                  dict(about=work, pins=[]), dict(about=dict(work, rel="context"))):
        assert author.call("cite", request_id="refused", entry=dict(title="x"), **extra) == -32602, extra

    # An imported or plain work gets its entry from a note, and stays as it is.
    old = reader.one("An imported report")
    assert old["entry"] is None and old["csl"] == dict(title="An imported report", DOI="https://doi.org/10.5555/IMPORTED")
    target = dict(uid=old["uid"], revision=1)
    full = dict(title="An imported report", DOI="10.5555/imported", author=[person("Old", "Io")], type="report")
    refused(full, CONFLICT, uid=old["uid"], expected=1)
    about = twice("cite", request_id="about-1", entry=full, about=target)
    refused(full, "work already has an entry, revise that", about=target)
    refused(full, "work already has an entry, revise that", about=changed)
    fixed = twice("cite", request_id="about-2", entry=dict(full, publisher="Synthetic Press"), about=target, uid=about["uid"], expected=1)
    twice("attach", request_id="about-3", work=target, name="large.pdf", sha256=sha(LARGE))
    row = reader.one("10.5555/imported")
    assert (row["uid"], row["revision"], row["origin"], row["entry"]) == (old["uid"], 1, "zotero", fixed)
    assert row["csl"]["publisher"] == "Synthetic Press" and [p["sha256"] for p in row["pdfs"]] == [sha(LARGE)]
    assert reader.bib("Old, Io") == [row]
    refused(dict(title="Plain work"), "record is not an entry, describe the work with about", uid=plain["uid"], expected=1)
    twice("cite", request_id="about-4", entry=dict(title="Plain work"), about=plain)
    assert reader.call("show", uid=plain["uid"])[0]["body"] == {"kept": 1}
    # An entry stays with its work, also when it is edited.
    refused(dict(title="Moved"), "entry belongs to another work", about=plain, uid=about["uid"], expected=2)
    refused(dict(title="Moved"), "entry belongs to another work", about=dict(uid=reader.one("Imported with a file")["uid"], revision=1),
            uid=about["uid"], expected=2)

    # An ordinary write follows the same rules where it touches an entry or an attachment.
    def written(text, kind="work", title="Bypass", **record):
        found = author.call("write", request_id="bypass", record=dict(kind=kind, title=title, text="x", **record))
        assert found == text, (record, found)

    def csl(**more):
        return {"csl": dict(dict(type="book", title="Bypass"), **more)}

    linked = [dict(target, rel="context")]
    written(f"DUPLICATE DOI: {old['uid']}", body=csl(DOI="10.5555/imported"))
    written("invalid entry", body=csl(DOI="10.5555/IMPORTED"))
    written("invalid entry", body=csl(**{"citation-key": "rkb-" + second["uid"]}))
    written("work already has an entry, revise that", "note", body=csl(), pins=linked)
    written("record is not an entry, describe the work with about", body=csl(), uid=plain["uid"], expected=1)
    written("record is an entry, revise it as one", uid=second["uid"], expected=1)
    written("record is an entry, revise it as one", "note", uid=about["uid"], expected=2)
    written("record is an entry, revise it as one", "note", uid=about["uid"], expected=2, pins=linked)
    written("entry belongs to another work", "note", body=csl(), uid=about["uid"], expected=2, pins=[dict(plain, rel="context")])
    for key in ("Caf\u00e9", "Cafe\u0301", "foo\t", " foo", "a b", "a,b", "\u212b", ""):
        written("invalid entry", body=csl(**{"citation-key": key}))
    # An attachment can be renamed, moved and detached, but never becomes the second one of its work.
    spare = twice("cite", request_id="spare", entry=dict(title="Spare"))
    mobile = twice("attach", request_id="spare-pdf", work=spare, name="alpha.pdf", sha256=sha(ALPHA))
    written("PDF is already attached to this work", "note", uid=mobile["uid"], expected=1, pins=[dict(second, rel="context")])
    move = dict(kind="note", title="Renamed", text="x", uid=mobile["uid"])
    assert author.call("write", request_id="renamed", record=dict(move, expected=1, pins=[dict(spare, rel="context")]))
    assert [p["title"] for p in reader.one("Spare")["pdfs"]] == ["Renamed"]
    assert author.call("write", request_id="moved", record=dict(move, expected=2, pins=[dict(plain, rel="context")]))[0]["revision"] == 3
    assert reader.one("Spare")["pdfs"] == [] and [p["uid"] for p in reader.one("Plain work")["pdfs"]] == [mobile["uid"]]
    assert author.call("write", request_id="detached", record=dict(move, expected=3))[0]["revision"] == 4
    # A detached one cannot come back as an entry, which would bring its PDF along.
    assert author.call("write", request_id="posing", record=dict(move, expected=4, title="Posing", body=csl(title="Posing")))
    refused(dict(title="Posing"), "attachment cannot be an entry", uid=mobile["uid"], expected=5, about=dict(second, revision=1))
    written("attachment cannot be an entry", "note", body=csl(), uid=mobile["uid"], expected=5, pins=[dict(second, rel="context")])
    # Each identifier of a plain work counts by itself.
    for i, (body, kept) in enumerate((({"DOI": "10.5555/T", "URL": "not a link"}, {"DOI": "10.5555/t"}),
                                      ({"doi": "none", "url": "https://example.invalid/t"}, {"URL": "https://example.invalid/t"}),
                                      ({"DOI": "none", "URL": "none"}, {}))):
        legacy = author.call("write", request_id=f"legacy-{i}", record=dict(kind="work", title=f"Legacy {i}", text="x", body=body))[0]
        reply = reader.raw("export", project="demo", format="csl-json", find=legacy["uid"])
        assert json.loads(reply["content"][0]["text"]) == [dict(id="rkb-" + legacy["uid"], type="document", title=f"Legacy {i}", **kept)]
    # A plain write cannot pass as an attachment.
    pdf = dict(kind="note", title="alpha.pdf", text="PDF of the linked work", body={"pdf": dict(name="alpha.pdf", sha256=sha(ALPHA))},
               pins=[dict(plain, rel="context")])
    assert author.call("write", request_id="posed", record=pdf)[0]["revision"] == 1
    assert author.call("attach", request_id="posed", work=plain, name="alpha.pdf", sha256=sha(ALPHA)) == (
        "request id reused with different data")
    assert reader.one("Plain work")["pdfs"] == []
    print("PASS bibliography: identity, edits, conflicts, named duplicates, invalid entries, imported and plain works")

    # Import reports on each item, and a retry finds what is stored.
    batch = [dict(id="mora2018", type="book", title="Moraines & 50% {invented}", author=[{"family": "Mora", "given": "Li",
                  "non-dropping-particle": "de"}, person("Rock and Sons", "")], issued={"date-parts": [["2018"]]},
                  publisher="Synthetic_Press", custom={"kept": [1, "2.50"]}),
             dict(id=17, title="Again", DOI="10.5555/demo.1"), dict(id="x", DOI="10.5555/none"),
             dict(id="http://example.invalid/items/5", type="chapter", title="Without a key", issued={"date-parts": [[None]]})]
    result = author.call("import", request_id="batch", items=batch)
    assert [r.get("revision") for r in result] == [1, None, None, 1] and result[2]["error"] == "Invalid entry: title is required"
    assert result[1]["error"] == f"DUPLICATE DOI: {work['uid']}; conflicting: title"
    assert author.call("import", request_id="batch", items=batch) == result
    assert author.call("import", request_id="many", items=[{}] * 51) == -32602
    mora = reader.one("mora2018")
    assert mora["csl"] == dict({k: v for k, v in batch[0].items() if k != "id"}, issued={"date-parts": [[2018]]}, **{"citation-key": "mora2018"})
    assert "citation-key" not in reader.one("Without a key")["csl"]

    def exported(server, form, **page):
        reply = server.raw("export", project="demo", format=form, **page)
        return reply["content"][0]["text"], json.loads(reply["content"][1]["text"])

    text, report = exported(reader, "bibtex", limit=50)
    assert report["entries"] == len(reader.bib(limit=50)) == text.count("\n}\n") and not report["skipped"] and report["next_offset"] is None
    assert "@book{mora2018,\n  author = {de Mora, Li and {Rock and Sons}},\n  title = {{Moraines \\& 50\\% \\textbraceleft{}invented\\textbraceright{}}},\n" in text
    assert "publisher = {Synthetic\\_Press}" in text and "pages = {11--19}" in text and "month = {5}" in text
    assert "author = {Zeta, Ann and Alpha, Bo and {The Synthetic and Imaginary Group}}" in text
    assert "doi = {10.5555/demo.1}" in text and balanced(text)
    assert report["missing"][mora["uid"]] == ["DOI", "URL"]
    keys = re.findall(r"^@\w+\{(.*),$", text, re.M)
    assert len(set(keys)) == report["entries"]
    brace = twice("cite", request_id="brace", entry=dict(title="left {", author=[{"literal": "} right"}], URL="https://example.invalid/{"))
    text, _ = exported(reader, "bibtex", find=brace["uid"])
    assert balanced(text) and "title = {{left \\textbraceleft{}}}" in text and "%7B" in text
    text, report = exported(reader, "csl-json", limit=3)
    assert report["next_offset"] == 3 and len(json.loads(text)) == 3

    # Domains stay apart: nothing tells that another project has the same paper, entry or file.
    alone = twice("cite", other, request_id="cite-1", entry=ENTRY)
    assert alone["uid"] != work["uid"] and other.bib(work["uid"], "other") == [] and other.bib("-", "demo") == -32602
    assert other.call("pdf", uid=note["uid"]) == [] and other.call("inbox") == []
    assert other.call("attach", request_id="x", work=alone, name="alpha.pdf", sha256=sha(ALPHA)) == "PDF is not in the inbox"
    assert other.call("attach", request_id="x", work=work, name="alpha.pdf", sha256=sha(ALPHA)) == "invalid or stale pin"
    (store / "inbox" / "other" / "same.pdf").write_bytes(ALPHA)
    assert other.call("inbox")[0]["works"] == []
    twice("attach", other, request_id="x", work=alone, name="same.pdf", sha256=sha(ALPHA))
    assert len(saved(store)) == 3

    # Malformed files and names never get in.
    outside = tmp / "outside.pdf"
    outside.write_bytes(ALPHA)
    (inbox / "text.pdf").write_bytes(b"plain text")
    (inbox / "empty.pdf").touch()
    (inbox / "cut.pdf").write_bytes(paper("cut")[:-40])
    (inbox / "link.pdf").symlink_to(outside)
    os.link(outside, inbox / "hard.pdf")
    os.mkfifo(inbox / "pipe.pdf")
    (inbox / "folder.pdf").mkdir()
    (inbox / ".hidden.pdf").write_bytes(ALPHA)
    (inbox / "notes.txt").write_bytes(ALPHA)
    with open(inbox / "huge.pdf", "wb") as f:
        f.truncate((64 << 20) + 1)
    odd = "linked, special or unreadable file"
    found = {r["name"]: r["problem"] for page in (0, 10) for r in author.call("inbox", offset=page)}
    assert found == {"text.pdf": "not a PDF", "empty.pdf": "not a PDF", "cut.pdf": "incomplete or damaged PDF", "huge.pdf": "PDF is too large",
                     "large.pdf": None, "link.pdf": odd, "hard.pdf": odd, "pipe.pdf": odd, "folder.pdf": odd}, found
    fresh, state = paper("never stored"), content(store)

    def attach(name, digest=sha(fresh)):
        return author.call("attach", request_id="refused", work=changed, name=name, sha256=digest)

    for name, why in found.items():
        assert attach(name) == (why or "PDF in the inbox has changed"), name
    outside.unlink()
    outside.write_bytes(fresh)
    for name in ("../../../outside.pdf", str(outside), "../other/same.pdf", ".hidden.pdf", "notes.txt", "none.pdf", "a\tb.pdf"):
        assert attach(name) == "PDF is not in the inbox", name
    for digest in ("", "x" * 64, sha(fresh).upper(), "../" + sha(fresh)):
        assert attach("large.pdf", digest) == -32602
    assert content(store) == state and len(saved(store)) == 3

    # Readers can query and export, but not change anything, whichever permission is missing.
    listed = [t["name"] for t in reader.ask("tools/list", {})["tools"]]
    assert listed[5:] == ["rkb_bib", "rkb_export", "rkb_pdf"]
    for name in ("cite", "import", "attach", "inbox", "write"):
        assert reader.call(name) == -32602
    blocked = scoped("shelf", socket=True)
    assert blocked.process.wait(PATIENCE) == 1
    servers.remove(blocked)
    # A hold stops everything at once, and nothing goes around it.
    service.hold("demo")
    assert author.call("cite", request_id="held", entry=dict(title="Held")) == UNKNOWN
    assert author.call("attach", request_id="held-2", work=changed, name="large.pdf", sha256=sha(LARGE)) == UNKNOWN
    held = author.raw("import", request_id="held-3", items=[dict(title="Held"), dict(title="Too")])
    assert held["isError"] and len(json.loads(held["content"][0]["text"])) == 1
    assert reader.bib() == reader.call("pdf", uid=note["uid"]) == author.call("inbox") == FAILED
    assert content(store) == state
    service.tell("open demo", "open demo")
    assert twice("cite", request_id="held", entry=dict(title="Held"))["revision"] == 1
    # Several agents enter one paper: one work, and the others are told which.
    team = [scoped("demo", socket=True) for _ in range(4)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        ends = list(pool.map(lambda i: team[i].call("cite", request_id=f"race-{i}", entry=dict(title="Raced", DOI="10.5555/race")), range(4)))
    (won,) = [x[0] for x in ends if type(x) is list]
    assert sum(x == f"DUPLICATE DOI: {won['uid']}" for x in ends) == 3, ends
    print("PASS exchange, domain separation, malformed files, denial, hold and concurrent entries")

    # A killed queue: what was stored is found again with the same request.
    (inbox / "fresh.pdf").write_bytes(fresh)
    service.process.kill()
    service.process.wait()
    assert author.call("attach", request_id="crash", work=changed, name="fresh.pdf", sha256=sha(fresh)) == UNKNOWN
    shutil.rmtree(run)
    # An interrupted copy, or a whole one that no record lists, is no obstacle.
    (store / "documents" / f"part-{sha(fresh)}").write_bytes(b"half")
    service = Queue(store)
    crash = twice("attach", request_id="crash", work=changed, name="fresh.pdf", sha256=sha(fresh))
    assert fetch(reader, crash["uid"]) == fresh and not [n for n in saved(store) if n.startswith("part-")]
    orphan = paper("orphan")
    (inbox / "orphan.pdf").write_bytes(orphan)
    (store / "documents" / sha(orphan)).write_bytes(orphan[:-1])
    unlisted = dict(request_id="orphan", work=changed, name="orphan.pdf", sha256=sha(orphan))
    assert author.call("attach", **unlisted) == "stored PDF is missing or damaged"
    (store / "documents" / sha(orphan)).write_bytes(orphan)
    orphaned = twice("attach", **unlisted)
    # The disk refuses the file: nothing is stored, the queue goes on, and the same request works later.
    if os.geteuid() != 0:
        blocked = paper("blocked")
        (inbox / "blocked.pdf").write_bytes(blocked)
        late = dict(request_id="late", work=changed, name="blocked.pdf", sha256=sha(blocked))
        state = content(store)
        (store / "documents").chmod(0o500)
        assert author.call("attach", **late) == "cannot store the PDF"
        (store / "documents").chmod(0o700)
        assert content(store) == state and sha(blocked) not in saved(store)
        twice("attach", **late)
    # Damage is never returned as the paper, and doctor finds it.
    place = store / "documents" / sha(fresh)
    for damage in (fresh[:-1], fresh[:-1] + b"X", None):
        place.unlink()
        if damage is not None:
            place.write_bytes(damage)
        assert author.call("pdf", uid=crash["uid"]) == FAILED
        assert cli("doctor", ok=False) == "rkb: document missing or damaged\n"
    place.write_bytes(fresh)
    assert fetch(reader, crash["uid"]) == fresh
    service.stop()
    assert cli("doctor")[0]["documents"] == len(saved(store))
    db = sqlite3.connect(store / "store.db")
    assert db.execute(imported).fetchall() == history
    assert db.execute("pragma user_version").fetchone() == (1,)
    db.close()
    print("PASS interruptions: kill, partial and unlisted files, refused storage, damage and unchanged imports")

    # Without the queue, the same answers and the same receipts.
    direct = scoped("demo")
    assert direct.call("cite", request_id="cite-1", entry=ENTRY) == [work] and fetch(direct, big["uid"]) == LARGE
    assert direct.call("attach", request_id="crash", work=changed, name="fresh.pdf", sha256=sha(fresh)) == [crash]
    rows = direct.bib(limit=50)
    assert len(rows) == 18, len(rows)
    for args in (["cite", "x"], ["attach", "x"], ["inbox"], ["--project", "demo", "cite", "x"], ["--project", "demo", "inbox"]):
        cli(*args, data=b"{}", ok=False)
    text = exported(direct, "bibtex", limit=50)

    def tool(name, *args, status=0, home=store):
        p = subprocess.run([str(tmp / "bin" / name), *map(str, args)], capture_output=True, text=True, timeout=PATIENCE,
                           env={"PATH": os.defpath, "RKB_HOME": str(home)})
        assert p.returncode == status, (p.stdout, p.stderr)
        return p.stdout

    # A backup has everything but the inbox. Restored, it answers alike and knows the same requests.
    tool("rkb-archive", "backup", store, tmp / "backup")
    tool("rkb-archive", "restore", tmp / "backup", tmp / "restored")
    again = scoped("demo", home=tmp / "restored")
    assert saved(tmp / "restored") == saved(store) and not (tmp / "restored" / "inbox").exists()
    assert again.bib(limit=50) == rows and exported(again, "bibtex", limit=50) == text and fetch(again, note["uid"]) == ALPHA
    assert again.call("attach", request_id="pdf-1", work=work, name="alpha.pdf", sha256=sha(ALPHA)) == [note]
    assert cli("doctor", home=tmp / "restored") == cli("doctor")
    # Split stores each have their own entries, files and receipts.
    tool("rkb-split", tmp / "backup", tmp / "domains")
    half, rest = scoped("demo", home=tmp / "domains" / "demo"), scoped("other", home=tmp / "domains" / "other")
    assert half.bib(limit=50) == rows and fetch(half, orphaned["uid"]) == orphan
    assert half.call("cite", request_id="about-1", entry=full, about=target) == [about]
    assert set(saved(tmp / "domains" / "other")) == {sha(ALPHA)} and len(rest.bib(slug="other")) == 1

    # A whole bibliography as files, to another store and back. Works with one title are told apart only by hand.
    exports = tool("rkb-bib", "export", "csl-json", "--", "--project", "demo")
    (tmp / "items.json").write_text(exports)
    cli("init", home=tmp / "new")
    cli("write", "seed", data=b'{"project":"demo","kind":"question","title":"seed","text":"seed"}', home=tmp / "new")
    load = ("rkb-bib", "import", "load", tmp / "items.json", "--", "--project", "demo")
    tool(*load, status=1, home=tmp / "new")
    results = [json.loads(x) for x in tool(*load, "--allow-write", status=1, home=tmp / "new").splitlines()]
    left = {r["item"]: r["error"] for r in results if "error" in r}
    assert left and all("DUPLICATE title" in x and json.loads(exports)[i]["title"] == "Caf\u00e9 notes" for i, x in left.items())
    back = json.loads(tool("rkb-bib", "export", "csl-json", "--", "--project", "demo", home=tmp / "new"))

    def known(items):
        return sorted(json.dumps({k: v for k, v in x.items() if k != "id"}, sort_keys=True) for x in items)

    assert known(back) == known(x for i, x in enumerate(json.loads(exports)) if i not in left)
    assert tool("rkb-bib", "export", "bibtex", "--", "--project", "demo").count("\n}\n") == len(rows)

    # Keys that an earlier version or an import left on two works, or in the reserved form, never give one name twice.
    db = sqlite3.connect(tmp / "new" / "store.db", isolation_level=None)
    db.execute("begin")
    for i, key in enumerate(("Twin2020", "twin2020", "rkb-" + "0" * 32, "Caf\u00e9", "Cafe\u0301", "foo", "foo\t",
                             5, "single")):
        number = db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero',?)", (str(i),)).lastrowid
        db.execute("insert into revision(id,n,title,text,body) values(?,1,?,'x',?)", (number, f"Twin {i}", json.dumps(
            {"csl": {"type": "book", "title": f"Twin {i}", "citation-key": key}})))
    db.execute("commit")
    db.close()
    names = [x["id"] for x in json.loads(tool("rkb-bib", "export", "csl-json", "--", "--project", "demo", home=tmp / "new"))]
    assert len({x.lower() for x in names}) == len(names) == len(back) + 9 and {"single", "foo"} < set(names)
    assert not {"Twin2020", "twin2020", "rkb-" + "0" * 32, "Caf\u00e9", "Cafe\u0301", "foo\t", "5"} & set(names)

    # Items too large for one request or one result of the queue are taken in smaller groups.
    service = Queue(store)
    heavy = [dict(id=f"heavy{i}", type="book", title=f"Heavy {i}", abstract="\u6e2c" * 120_000) for i in range(12)]
    (tmp / "heavy.json").write_text(json.dumps(heavy))
    through = ("--socket", run / "queue.sock", "--project", "demo")
    for _ in range(2):
        assert tool("rkb-bib", "import", "heavy", tmp / "heavy.json", "--", *through, "--allow-write").count('"revision": 1') == 12
    assert tool("rkb-bib", "export", "csl-json", "--", *through).count('"id": "heavy') == 12
    service.stop()
    print("PASS direct mode, backup, restore, split and file exchange: same entries, PDFs and receipts")

    def new(name):
        home = tmp / name
        cli("init", home=home)
        for slug in ("demo", "other", "shelf"):
            cli("write", "seed-" + slug, data=json.dumps(dict(project=slug, kind="question", title="seed", text="seed")).encode(), home=home)
            (home / "inbox" / slug).mkdir(parents=True)
        return home

    def legacy(home, *items):
        """Works as an import or an earlier version may have left them, past every rule for entries."""
        db = sqlite3.connect(home / "store.db", isolation_level=None)
        db.execute("begin")
        uids = []
        for item in items:
            number = db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero',?)", (os.urandom(8).hex(),)).lastrowid
            db.execute("insert into revision(id,n,title,text,body) values(?,1,?,'x',?)", (number, item["title"], json.dumps({"csl": item})))
            uids += db.execute("select uid from record where id=?", (number,)).fetchone()
        db.execute("commit")
        db.close()
        return uids

    # A damaged store links records of two projects in both directions. Neither side shows, or is held to, the other.
    crossed = new("crossed")
    near, far = scoped("demo", home=crossed), scoped("other", home=crossed)
    foreign = paper("of another project")
    (crossed / "inbox" / "other" / "f.pdf").write_bytes(foreign)
    bare = near.call("write", request_id="1", record=dict(kind="work", title="Bare", text="x"))[0]
    own = near.call("cite", request_id="2", entry=dict(title="Own", DOI="10.5555/own"))[0]
    there = far.call("write", request_id="1", record=dict(kind="work", title="There", text="x"))[0]
    carrier = far.call("attach", request_id="2", work=there, name="f.pdf", sha256=sha(foreign))[0]
    teller = far.call("cite", request_id="3", entry=dict(title="Foreign words", DOI="10.5555/foreign"), about=there)[0]
    before = near.bib(), [near.raw("export", project="demo", format=form) for form in ("csl-json", "bibtex")]
    beyond = far.bib(slug="other")
    db = sqlite3.connect(crossed / "store.db")
    db.execute("drop trigger same_project")
    for src, dst in ((carrier, bare), (carrier, own), (teller, bare), (teller, own), (own, there)):
        db.execute("insert into edge(src,sn,rel,dst,dn) select a.id,1,'context',b.id,1 from record a,record b where a.uid=? and b.uid=?",
                   (src["uid"], dst["uid"]))
    db.commit()
    db.close()
    assert before == (near.bib(), [near.raw("export", project="demo", format=form) for form in ("csl-json", "bibtex")])
    assert far.bib(slug="other") == beyond and near.bib("foreign words") == near.bib("10.5555/foreign") == []
    assert near.call("pdf", uid=carrier["uid"]) == [] and near.call("links", uid=bare["uid"]) == []
    (crossed / "inbox" / "demo" / "f.pdf").write_bytes(foreign)
    assert near.call("inbox")[0]["works"] == [] and far.call("inbox")[0]["works"] == [there["uid"]]
    assert near.call("attach", request_id="3", work=bare, name="f.pdf", sha256=sha(foreign))[0]["revision"] == 1
    assert near.call("inbox")[0]["works"] == [bare["uid"]] and near.one(bare["uid"])["pdf_count"] == 1
    assert near.call("cite", request_id="4", entry=dict(title="Bare"), about=bare)[0]["revision"] == 1

    # One set of rules for entries, whether they come from the CLI, directly or through the queue.
    strict = new("strict")
    ancient = [dict(kind="work", title=title, text="x", body={"csl": csl}) for title, csl in (
        ("Cafe\u0301 of old", dict(type="book", title="Cafe\u0301 of old", author="A. Body")), ("Listed", ["x"]))]
    kept = []
    db = sqlite3.connect(strict / "store.db", isolation_level=None)
    db.execute("begin")
    for i, record in enumerate(ancient):
        number = db.execute("insert into record(project,kind,origin) values('demo','work','local')").lastrowid
        db.execute("insert into revision(id,n,title,text,body) values(?,1,?,?,?)", (number, record["title"], "x", json.dumps(record["body"])))
        db.execute("insert into receipt values(?,?,?,1)",
                   (b"4:demoancient-%d" % i, json.dumps(record, ensure_ascii=False, sort_keys=True), number))
        kept += db.execute("select uid from record where id=?", (number,)).fetchone()
    db.execute("commit")
    db.close()
    service = Queue(strict)
    ways = [scoped("demo", home=strict), scoped("demo", socket=True)]

    def everywhere(csl, text, title=None):
        record = dict(kind="work", title=title or csl["title"], text="x", body={"csl": csl})
        assert cli("write", "bad", data=json.dumps(dict(record, project="demo")).encode(), ok=False, home=strict) == f"rkb: {text}\n", csl
        for way in ways:
            # rkb-mcp itself refuses blank text and numbers that it cannot read.
            assert way.call("write", request_id="bad", record=record) in (text, -32602), csl

    cafe = ways[0].call("cite", request_id="cafe", entry=dict(title="Cafe\u0301", type="book"))[0]
    everywhere(dict(type="book", title="Caf\u00e9"), f"DUPLICATE title: {cafe['uid']}")
    good = dict(type="book", title="Good")
    for csl in (dict(good, title="Cafe\u0301"), dict(good, publisher="Cafe\u0301"), dict(good, custom=[{"e\u0301": 1}]), dict(good, title="\u212b"),
                dict(good, title="\u1112\u1161\u11ab"), dict(good, title="a\u0301\u0323"), dict(good, author="A. Body"), dict(good, author=["A"]),
                dict(good, author=[{}]), dict(good, author=[{"given": "A"}]), dict(good, author=[{"family": " \u00a0", "literal": "x"}]),
                dict(good, author=[{"family": "A", "given": 4}]), dict(good, author=[{"family": "A", "suffix": None}]), dict(good, id="good"),
                dict(good, title="\u00a0"), dict(good, publisher=5), dict(good, publisher=""), dict(good, volume=[1]), dict(good, page=True),
                dict(good, type="Book"), dict(good, type="a b"), dict(good, type=""), dict(good, URL="file:///x"), dict(good, URL="https://"),
                dict(good, URL="https://a b"), *(dict(good, DOI=x) for x in ("10.5/x", "10.5555/", "10.5555/a b", "10.5555./a", "10.5555/A", "x10.5555/a")),
                *(dict(good, issued=x) for x in ("2020", {"raw": "2020"}, {"raw": "\uff12\uff10\uff12\uff10-40"}, {"literal": " 2020-40"}, {"raw": 2020}, {"date-parts": []}, {"date-parts": [2020]},
                  {"date-parts": [[]]}, {"date-parts": [["2020"]]}, {"date-parts": [[0]]}, {"date-parts": [[2020, 17]]}, {"date-parts": [[2020, 1, 32]]},
                  {"date-parts": [[2020, 1, 1, 1]]}, {"date-parts": [[1], [2], [3]]}, {"date-parts": None}))):
        everywhere(csl, "invalid entry")
    # A csl of another type makes no plain work or note, which would escape the rules. Without csl it stays plain.
    everything = len(ways[0].bib(limit=50))
    for wrong in (["x"], [], "oops", "", None, 4, 1.5, True, False):
        everywhere(wrong, "invalid entry", title="Caf\u00e9")
        for way in ways:
            assert way.call("write", request_id="bad", record=dict(kind="note", title="x", text="x", body={"csl": wrong},
                                                                   pins=[dict(cafe, rel="context")])) == "invalid entry", wrong
    assert len(ways[0].bib(limit=50)) == everything
    aside = ways[0].call("write", request_id="aside", record=dict(kind="note", title="x", text="x", body={"csl": 4}))[0]
    assert ways[1].call("write", request_id="aside-2", record=dict(kind="note", title="x", text="x", body={"csl": 4}, uid=aside["uid"], expected=1,
                                                                   pins=[dict(cafe, rel="context")])) == "invalid entry"
    simple = ways[0].call("write", request_id="simple", record=dict(kind="work", title="Simple", text="x", body={"more": None}))[0]
    assert ways[0].one("Simple")["entry"] is None and ways[0].one(simple["uid"])["csl"] == {"title": "Simple"}
    # Numbers that Python could not read or write again would make an entry that cannot be exported.
    for value, text in (("1e999", "invalid entry"), ("-1e999", "invalid entry"), ("1" * 4301, "invalid entry"), ("[" * 401 + "]" * 401, "invalid entry"),
                        (r'[1.7e308,-1e-999,"1e999 \\","\"[",-%s]' % ("1" * 4300), None)):
        for field in ("volume", "custom") if text else ("custom",):
            raw = '{"kind":"work","title":"Numbers","text":"x","body":{"csl":{"type":"book","title":"Numbers","%s":%s}}}' % (field, value)
            found = cli("--project", "demo", "--allow-write", "write", "numbers", data=raw.encode(), ok=not text, home=strict)
            assert text is None or found == f"rkb: {text}\n", (field, value[:20])
    text, report = exported(ways[1], "csl-json", find="Numbers")
    assert not report["skipped"] and json.loads(text)[0]["custom"][1:] == [0, "1e999 \\", '"[', -int("1" * 4300)]
    # All that rkb_cite makes of an entry passes, also where one form in Unicode needs more than one mark.
    for i, entry in enumerate((dict(title="p\u0304p at x\u0302", author=[{"family": "", "literal": "G"}, {"family": "A", "note": 5}]),
                               dict(title="a\u0301\u0323 \u1112\u1161\u11ab \ufa19 \u0958 c\u0301\u0327", issued={"literal": "circa 1900", "season": 1}),
                               dict(title="Fields", volume=1.5, issue=2, page="1-2", issued={"date-parts": [[-300], [1999, "12", 31]]}, note=None),
                               dict(title="Wide", issued={"raw": "\uff12\uff10\uff12\uff10"}), dict(title="Superscript", issued={"raw": "\u00b2\u2070\u00b2\u2070"}),
                               dict(title="Capital", DOI="10.5555.12/H\u0331", URL="HTTPS://example.invalid/\u00e9"))):
        (row,) = ways[i % 2].call("cite", request_id=f"fine-{i}", entry=entry)
        (seen,) = ways[0].bib(row["uid"])
        csl = seen["csl"]
        again = dict(kind="work", title=csl["title"], text="again", body={"csl": csl}, uid=row["uid"], expected=1)
        assert ways[1].call("write", request_id=f"again-{i}", record=again) == [dict(row, revision=2)]
    # A DOI that composes only in small letters is stored as ever, so that retries stay the same, but counts as one.
    assert ways[0].one("Capital")["csl"]["DOI"] == "10.5555.12/h\u0331" and ways[0].one("Wide")["csl"]["issued"] == {"date-parts": [[2020]]}
    assert ways[0].one("Listed")["csl"] == {"title": "Listed"}
    everywhere(dict(type="book", title="Small", DOI="10.5555.12/\u1e96"), f"DUPLICATE DOI: {ways[0].one('Capital')['uid']}")
    # Each spelling finds it, also the one that an export gives, although its text now has neither. So do the filters and pages.
    capital = ways[0].one("Capital")
    imported_doi, upper = legacy(strict, dict(type="book", title="By import", DOI="https://doi.org/10.5555.13/\u1e96"),
                                 dict(type="book", title="Upper", DOI="10.5555.14/E\u0301"))
    # A capital that composes stays a capital, in an export and when compared.
    text, _ = exported(ways[1], "csl-json", find=upper)
    assert json.loads(text)[0]["DOI"] == "10.5555.14/\u00c9"
    everywhere(dict(type="book", title="Composed", DOI="10.5555.14/\u00c9"), f"DUPLICATE DOI: {upper}")
    everywhere(dict(type="book", title="Composed", DOI="10.5555.14/E\u0301"), "invalid entry")
    for way in ways:
        for spelling in ("10.5555.14/\u00c9", "10.5555.14/E\u0301"):
            assert way.call("cite", request_id="bad", entry=dict(title="Composed", DOI=spelling)).startswith(f"DUPLICATE DOI: {upper}")
    for way in ways:
        text, _ = exported(way, "csl-json", find=capital["uid"])
        assert json.loads(text)[0]["DOI"] == "10.5555.12/\u1e96"
        assert way.call("search", project="demo", phrase="10.5555.12") == []
        for uid, spellings in ((capital["uid"], ("10.5555.12/\u1e96", "10.5555.12/h\u0331", "10.5555.12/H\u0331", "https://doi.org/10.5555.12/\u1e96")),
                               (imported_doi, ("10.5555.13/\u1e96", "10.5555.13/h\u0331", "doi:10.5555.13/H\u0331")),
                               (upper, ("10.5555.14/\u00c9", "10.5555.14/E\u0301", "https://doi.org/10.5555.14/\u00c9"))):
            for spelling in spellings:
                assert [x["uid"] for x in way.bib(spelling)] == [uid] and way.bib(spelling, offset=1) == [], spelling
                for form in ("csl-json", "bibtex"):
                    text, report = exported(way, form, find=spelling)
                    assert report["entries"] == 1 and "rkb-" + uid in text, spelling
        for other_doi in ("10.5555.12/h", "10.5555.12/\u1e96x", "10.5555.12/", "10.", "10.5555.12/\u1e97"):
            assert way.bib(other_doi) == [], other_doi
    elsewhere = scoped("other", home=strict)
    assert elsewhere.bib("10.5555.12/\u1e96", "other") == []
    assert cli("--project", "other", "bib", "demo", "10.5555.12/\u1e96", home=strict) == []
    # What was stored before still answers its own request, and counts as the same work.
    for way in ways:
        for i, record in enumerate(ancient):
            assert way.call("write", request_id=f"ancient-{i}", record=record) == [dict(uid=kept[i], revision=1)]
        assert way.call("cite", request_id="bad", entry=dict(title="Caf\u00e9 of old")).startswith(f"DUPLICATE title: {kept[0]}")
    service.stop()
    print("PASS damaged links between projects, and one set of rules for entries on every path")

    # A whole DOI finds only works whose own DOI it is, although a phrase cannot tell some of them apart.
    exact = new("exact")
    service = Queue(exact)
    ways = [scoped("demo", home=exact), scoped("demo", socket=True)]

    def added(request, title, **more):
        (first,), (again,) = (way.call("cite", request_id=request, entry=dict(title=title, **more)) for way in ways)
        assert first == again
        return first["uid"]

    def finds(find, *uids):
        """Every way to look finds these in order, on one page or on pages of one work."""
        for way in ways:
            assert [x["uid"] for x in way.bib(find)] == list(uids), find
            pages = [way.bib(find, limit=1, offset=i) for i in range(len(uids) + 1)]
            assert [[x["uid"] for x in page] for page in pages] == [*([uid] for uid in uids), []], find
            keys = [x["key"] or "rkb-" + x["uid"] for x in way.bib(find)]
            for form in ("csl-json", "bibtex"):
                def names(**page):
                    text, report = exported(way, form, find=find, **page)
                    found = [x["id"] for x in json.loads(text)] if form == "csl-json" else re.findall(r"^@\w+\{(.*),$", text, re.M)
                    assert report["entries"] == len(found) and not report["skipped"], find
                    return found, report["next_offset"]

                assert names() == (keys, None), find
                assert [names(limit=1, offset=i) for i in range(len(uids) + 1)] == [*(([k], i) for i, k in enumerate(keys, 1)), ([], None)], find

    dot, dash, longer, below, short = (added(f"near-{i}", f"Near {i}", DOI="10.5555/" + x)
                                       for i, x in enumerate(("demo.1", "demo-1", "demo.10", "demo.1.a", "demo")))
    named = added("named", "Named like one", **{"citation-key": "10.5555/key"})
    owner = added("owner", "Owner of it", DOI="10.5555/KEY")
    telling = added("telling", "Telling", abstract="It cites 10.5555/demo.1 and 10.5555/absent, and costs 10. percent more.")
    for x, uids in (("demo.1", [dot]), ("DEMO.1", [dot]), ("demo-1", [dash]), ("demo.10", [longer]), ("demo.1.a", [below]), ("demo", [short]),
                    ("key", [owner]), ("absent", []), ("demo_1", []), ("demo/1", []), ("demo.", []), ("dem", []), ("demo.1.", [])):
        finds("10.5555/" + x, *uids)
        finds("https://doi.org/10.5555/" + x, *uids)
    for before in ("doi:", "DOI: ", "http://doi.org/", "HTTPS://DX.DOI.ORG/", "http://dx.doi.org/", " \t", "\u2003doi:\n"):
        finds(before + "10.5555/demo.1\u00a0\n", dot)
    # Other texts are phrases as before, also with part of a DOI, and a link of a publisher still leads to its work.
    finds("10.5555", named, dot, dash, longer, below, short, owner, telling)
    finds("costs 10. percent", telling)
    finds("cites 10.5555", telling)
    finds("https://journal.invalid/doi/10.5555/demo.1", dot)
    finds("Named like one", named)
    finds(dot, dot)
    for way in ways:
        assert {x["uid"] for x in way.call("search", project="demo", phrase="10.5555/demo.1")} == {dot, dash, below, telling}

    # A DOI of an older entry or a plain work counts as what an export gives, for finding it and for duplicates.
    spellings = ("{}\t", "\n {}", "{}\u2003", "\u00a0{}\x1f\r\n", "DOI:\t{} ", "\x1chttps://doi.org/{}\u3000", "HTTP://DX.doi.org/{}\u0085")
    older, records, name = [], {}, "10.5555.{}/Caf{}.{}"
    for i, spelling in enumerate(spellings):
        old, bare = (spelling.format(name.format(kind, "E\u0301", i)) for kind in (1, 2))
        older += [(old, name.format(1, "\u00c9", i), f"Kept {i}", *legacy(exact, dict(type="book", title=f"Kept {i}", DOI=old)))]
        records[f"bare-{i}"] = dict(kind="work", title=f"Bare {i}", text="x", body={"DOI": bare})
        older += [(bare, name.format(2, "\u00c9", i), f"Bare {i}", ways[i % 2].call("write", request_id=f"bare-{i}", record=records[f"bare-{i}"])[0]["uid"])]
    # Twice one DOI, and texts that an export gives no DOI for.
    twins = legacy(exact, dict(type="book", title="Twin A", DOI="10.5555.3/twin\t"), dict(type="book", title="Twin B", DOI="doi:10.5555.3/TWIN"))
    vague = [ways[0].call("write", request_id=f"vague-{i}", record=dict(kind="work", title=f"Vague {i}", text="x", body={"DOI": x}))[0]["uid"]
             for i, x in enumerate(("see 10.5555.4/x", "10.5555.4/x y", "10.5/x"))]
    before = content(exact)
    finds("10.5555.3/twin", *twins)
    finds("10.5555.4/x")
    for uid in vague:
        assert "DOI" not in json.loads(exported(ways[1], "csl-json", find=uid)[0])[0]
    for stored, doi, title, uid in older:
        small = "".join(c.lower() if c.isascii() else c for c in doi)
        for find in (stored, doi, small, "doi:" + doi, "https://doi.org/" + doi.replace("\u00c9", "E\u0301")):
            finds(find, uid)
        assert json.loads(exported(ways[0], "csl-json", find=doi)[0])[0]["DOI"] == small
        assert "doi = {" + small + "}" in exported(ways[1], "bibtex", find=doi)[0]
        for new_title in (title, "Another title"):
            record = dict(kind="work", title=new_title, text="x", body={"csl": dict(type="book", title=new_title, DOI=small)})
            assert cli("write", "bad", data=json.dumps(dict(record, project="demo")).encode(), ok=False, home=exact) == f"rkb: DUPLICATE DOI: {uid}\n"
            for way in ways:
                assert way.call("write", request_id="bad", record=record) == f"DUPLICATE DOI: {uid}"
                for spelling in (stored, doi):
                    assert way.call("cite", request_id="bad", entry=dict(title=new_title, DOI=spelling)).startswith(f"DUPLICATE DOI: {uid}")
    for request, record in records.items():
        assert [way.call("write", request_id=request, record=record)[0]["revision"] for way in ways] == [1, 1]
    assert content(exact) == before
    # The same title with really another DOI is another work, as before.
    added("other-doi", "Kept 0", DOI="10.5555.1/other")

    # No part of a date ever takes the place of another.
    gap = "issued has a date with a missing part"
    gaps = ([[2020, None, 5]], [[2020, "", 5]], [[None, 5, 3]], [["", 5]], [[None, None, 3]], [[2019], [2021, "", 5]], [[2019, None, 1], [2021]],
            [[2019], [None, 5]], [[2019], []], [[None], [2019]], [[], [2019, 5]])
    for way in ways:
        before = content(exact)
        for dates in gaps:
            assert way.call("cite", request_id="bad", entry=dict(title="Gap", issued={"date-parts": dates})) == "Invalid entry: " + gap, dates
        assert content(exact) == before
    for i, (dates, kept) in enumerate((([[2020]], [[2020]]), ([[2020, 5]], [[2020, 5]]), ([["2020", "5", None]], [[2020, 5]]), ([[2020, "", ""]], [[2020]]),
                                       ([[2020, None, None]], [[2020]]), ([[2019, 12, ""], [2020, None]], [[2019, 12], [2020]]), ([], None), ([[]], None),
                                       ([[None, "", None]], None), ([[""], []], None), (None, None))):
        uid = added(f"part-{i}", f"Partial {i}", issued={"date-parts": dates})
        assert ways[1].one(uid)["csl"].get("issued") == (kept and {"date-parts": kept}), dates
    # In a batch, each bad one is refused alone, and a retry gives the same.
    items = [dict(title="Batch first", issued={"date-parts": [[2020, 5, None]]}), *(dict(title="Gap", issued={"date-parts": x}) for x in gaps),
             dict(title="Gap", issued=[2020]), dict(title="Gap", issued={"date-parts": [2020]}), None, dict(title="Batch last", issued={"date-parts": [[2021]]})]
    results = [way.call("import", request_id="dates", items=items) for way in (*ways, *ways)]
    assert all(x == results[0] for x in results) and [x.get("error") for x in results[0]] == [
        None, *["Invalid entry: " + gap] * len(gaps), "Invalid entry: issued must be an object", "Invalid entry: issued needs date-parts such as [[2020, 5, 17]]",
        "Invalid entry: not a CSL-JSON item", None]
    # An older entry with such a date is named, not exported with a wrong one. Its own request still gives its receipt.
    broken = legacy(exact, *(dict(type="book", title=f"Broken {i}", issued={"date-parts": x}) for i, x in enumerate(gaps)))
    record = dict(kind="work", title="Broken receipt", text="x", body={"csl": dict(type="book", title="Broken receipt", issued={"date-parts": gaps[0]})})
    db = sqlite3.connect(exact / "store.db", isolation_level=None)
    db.execute("begin")
    number = db.execute("insert into record(project,kind,origin) values('demo','work','local')").lastrowid
    db.execute("insert into revision(id,n,title,text,body) values(?,1,?,'x',?)", (number, record["title"], json.dumps(record["body"])))
    db.execute("insert into receipt values(?,?,?,1)", (b"4:demobroken", json.dumps(record, ensure_ascii=False, sort_keys=True), number))
    (receipt,) = db.execute("select uid from record where id=?", (number,)).fetchone()
    db.execute("commit")
    db.close()
    before = content(exact)
    for way in ways:
        for form, empty in (("csl-json", "[]\n"), ("bibtex", "")):
            text, report = exported(way, form, find="Broken", limit=50)
            assert (text, report["entries"], report["skipped"]) == (empty, 0, {uid: gap for uid in (*broken, receipt)})
        assert way.call("write", request_id="broken", record=record) == [dict(uid=receipt, revision=1)]
        assert way.one(broken[0])["csl"]["issued"] == {"date-parts": gaps[0]}
    assert content(exact) == before

    # Ten files that very many works have still fit in one answer, which says how many there are.
    common = paper("common")
    db = sqlite3.connect(exact / "store.db", isolation_level=None)
    db.execute("begin")
    db.execute("insert into document values(?,?)", (sha(common), len(common)))
    for i in range(7000):
        number = db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero',?)", (f"common-{i}",)).lastrowid
        db.execute("insert into revision(id,n,title,text,body) values(?,1,?,'x','{}')", (number, f"Common {i}"))
        db.execute("insert into attachment values(?,?)", (number, sha(common)))
    holders = sorted(x for x, in db.execute("select uid from record join attachment using(id)"))
    db.execute("commit")
    db.close()
    for i in range(10):
        (exact / "inbox" / "demo" / f"{i}.pdf").write_bytes(common)
    for way in ways:
        found = way.call("inbox")
        assert [(x["name"], x["work_count"], x["works"]) for x in found] == [(f"{i}.pdf", 7000, holders[:1000]) for i in range(10)]
    service.stop()
    print("PASS exact DOIs, whole dates and bounded inbox answers, directly and through the queue")

    # An id in an older record was never checked as a key. An export does not make it one.
    ids = new("ids")
    asked = scoped("demo", home=ids)
    owner = asked.call("cite", request_id="1", entry=dict(title="Owner", **{"citation-key": "smith2020"}))[0]["uid"]
    book = dict(type="book")
    loose = legacy(ids, dict(book, title="One", id="smith2020"), dict(book, title="Two", id="Smith2020"), dict(book, title="Three", id="alone"),
                   dict(book, title="Four", id="same", author=[dict(family="Doe", suffix="Jr."), dict(family="Roe", suffix="Sr.", given="A")]),
                   dict(book, title="Five", id="same", issued={"date-parts": [[2020]]}))
    out = json.loads(tool("rkb-bib", "export", "csl-json", "--", "--project", "demo", home=ids))
    assert {x["id"] for x in out} == {"smith2020", *("rkb-" + uid for uid in loose)}
    assert [x["title"] for x in out if "citation-key" in x] == ["Owner"]
    text = tool("rkb-bib", "export", "bibtex", "--", "--project", "demo", home=ids)
    assert len(set(re.findall(r"^@\w+\{(.*),$", text, re.M))) == 6 and "author = {Doe, Jr., {} and Roe, Sr., A}" in text
    (tmp / "ids.json").write_text(json.dumps(out))
    moved = new("moved")
    assert tool("rkb-bib", "import", "ids", tmp / "ids.json", "--", "--project", "demo", "--allow-write", home=moved).count('"revision": 1') == 6
    assert known(json.loads(tool("rkb-bib", "export", "csl-json", "--", "--project", "demo", home=moved))) == known(out)
    # One item or record that is no use does not stop the others.
    mixed = scoped("demo", home=moved).call("import", request_id="mixed", items=[1, None, dict(title="Item A"), ["x"]])
    assert [r.get("error", "") for r in mixed] == ["Invalid entry: not a CSL-JSON item"] * 2 + ["", "Invalid entry: not a CSL-JSON item"]
    (tmp / "mixed.json").write_text(json.dumps([7, dict(title="\ud800"), dict(title="Item B", x=float("nan")), dict(title="Item C")]))
    said = tool("rkb-bib", "import", "mixed-2", tmp / "mixed.json", "--", "--project", "demo", "--allow-write", status=1, home=moved)
    assert ["error" in json.loads(x) for x in said.splitlines()] == [True, True, True, False]
    (tmp / "digits.json").write_text('[{"title":"Item D"},{"title":"Item E","issue":%s},{"title":"Item F"}]' % ("5" * 5000))
    said = tool("rkb-bib", "import", "digits", tmp / "digits.json", "--", "--project", "demo", "--allow-write", status=1, home=moved)
    assert ["error" in json.loads(x) for x in said.splitlines()] == [False, True, False]
    db = sqlite3.connect(moved / "store.db")
    for i, value in enumerate(("1" * 5000, "1e999")):
        db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero',?)", (f"n{i}",))
        db.execute("insert into revision(id,n,title,text,body) values(last_insert_rowid(),1,?,'x',?)",
                   (f"Number {i}", '{"csl":{"type":"book","title":"Number","volume":%s}}' % value))
    db.commit()
    db.close()
    _, report = exported(scoped("demo", home=moved), "csl-json", limit=50)
    assert report["entries"] == 10 and len(report["skipped"]) == 2

    # A work with many PDFs, and with very long titles for them, can still be found, listed in full and exported.
    crowd = new("crowd")
    service = Queue(crowd)
    host, guest = scoped("demo", socket=True), scoped("demo", write=False, socket=True)
    full = host.call("cite", request_id="1", entry=dict(title="Crowded", DOI="10.5555/crowd"))[0]
    notes = []
    for i in range(23):
        data = paper(f"copy {i}")
        if i < 4:  # around the end of a part and of a block of the digest
            size = (1 << 16) + (-9, -8, 0, 1 << 16)[i]
            data = paper("", 2 * size - 600 - len(paper("", size - 600)))
            assert len(data) == size
        (crowd / "inbox" / "demo" / "c.pdf").write_bytes(data)
        assert host.call("inbox")[0]["sha256"] == sha(data)
        notes += host.call("attach", request_id=f"pdf-{i}", work=full, name="c.pdf", sha256=sha(data))
    long = "\u6e2c" * 250_000
    for i, note in enumerate(notes[:3]):
        assert host.call("write", request_id=f"long-{i}", record=dict(kind="note", title=long, text="x", uid=note["uid"], expected=1,
                                                                      pins=[dict(full, rel="context")]))[0]["revision"] == 2
    for find in ("-", full["uid"], "10.5555/crowd"):
        row, rest = guest.bib(find, limit=1)[0], guest.bib(find, limit=1, pdf_offset=20)[0]
        assert row["pdf_count"] == rest["pdf_count"] == 23 and (len(row["pdfs"]), len(rest["pdfs"])) == (20, 3)
        assert [p["uid"] for p in row["pdfs"] + rest["pdfs"]] == sorted(n["uid"] for n in notes)
        assert sum(p["title"] == long[:200] for p in row["pdfs"] + rest["pdfs"]) == 3
    assert guest.call("show", uid=notes[0]["uid"])[0]["title"] == long
    text, report = exported(guest, "csl-json", limit=1)
    assert json.loads(text)[0]["title"] == "Crowded" and report["entries"] == 1
    assert cli("doctor", home=crowd)[0]["documents"] == 23
    service.stop()

    # With an inbox outside the store, an agent that can write files there needs nobody to attach a PDF.
    apart, folder = new("apart"), tmp / "shared" / "downloads"
    folder.mkdir(parents=True)
    (apart / "inbox" / "demo" / "unused.pdf").write_bytes(ALPHA)
    service = Queue(apart, "--inbox", f"demo={folder}")
    host, guest = scoped("demo", socket=True), scoped("other", socket=True)

    def told(server):
        return [json.loads(x["text"]) for x in server.raw("inbox")["content"]]

    assert told(host) == [[], {"folder": str(folder)}] and told(guest) == [[]]
    where = Path(told(host)[1]["folder"])
    (where / "new.pdf").write_bytes(ALPHA)
    (where / "link.pdf").symlink_to(where / "new.pdf")
    link, waiting = host.call("inbox")
    assert link["problem"] and link["sha256"] is None and (waiting["name"], waiting["sha256"]) == ("new.pdf", sha(ALPHA))
    item = host.call("cite", request_id="1", entry=ENTRY)[0]
    pinned = dict(request_id="2", work=item, sha256=sha(ALPHA))
    for name in ("link.pdf", "unused.pdf", "../downloads/new.pdf"):
        assert type(host.call("attach", name=name, **pinned)) is str, name
    kept = host.call("attach", name="new.pdf", **pinned)
    assert host.call("attach", name="new.pdf", **pinned) == kept and fetch(host, kept[0]["uid"]) == ALPHA
    assert host.call("inbox")[1]["works"] == [item["uid"]] and (where / "new.pdf").read_bytes() == ALPHA
    # The folder is checked at each use, not only at the start.
    where.chmod(0o770)
    assert host.call("inbox") == FAILED
    assert host.call("attach", request_id="3", work=item, name="new.pdf", sha256=sha(LARGE)) == "PDF is not in the inbox"
    where.chmod(0o700)
    # Nor may a link have taken the place of a directory above it.
    (tmp / "shared").rename(tmp / "elsewhere")
    (tmp / "shared").symlink_to(tmp / "elsewhere")
    assert host.call("inbox") == FAILED
    (tmp / "shared").unlink()
    (tmp / "elsewhere").rename(tmp / "shared")
    assert len(host.call("inbox")) == 2
    service.stop()
    print("PASS an inbox outside the store: found, used and checked each time, and only for its project")

    # An edit between two parts of an export: no file at all, instead of one that has a work twice and lacks another.
    busy = new("busy")
    changing = scoped("demo", home=busy)
    shelf = [r for i in (0, 50) for r in changing.call("import", request_id=f"b-{i}", items=[dict(title=f"Work {i + k:03}") for k in range(50)])]
    (tmp / "between").mkdir()
    shutil.copyfile(tools / "rkb-bib", tmp / "between" / "rkb-bib")
    (tmp / "between" / "rkb-mcp").write_text(f"""#!{sys.executable} -ISB
import subprocess, sys
server = subprocess.Popen([{str(tmp / "bin" / "rkb-mcp")!r}, *sys.argv[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
for number, line in enumerate(sys.stdin.buffer):
    server.stdin.write(line)
    server.stdin.flush()
    answer = server.stdout.readline()
    if number == 0:
        subprocess.run([{rkb!r}, "--store", {str(busy)!r}, "--project", "demo", "--allow-write", "write", "between"], check=True,
                       input=open({str(tmp / "between" / "record")!r}, "rb").read(), stdout=subprocess.DEVNULL)
    sys.stdout.buffer.write(answer)
    sys.stdout.buffer.flush()
server.stdin.close()
""")
    for name in ("rkb-bib", "rkb-mcp"):
        (tmp / "between" / name).chmod(0o700)

    def interrupted(form, **record):
        (tmp / "between" / "record").write_text(json.dumps(dict(dict(kind="work", text="x"), **record)))
        p = subprocess.run([tmp / "between" / "rkb-bib", "export", form, "--", "--project", "demo"], capture_output=True, text=True,
                           timeout=PATIENCE, env={"PATH": os.defpath, "RKB_HOME": str(busy)})
        db = sqlite3.connect(busy / "store.db")
        db.execute("delete from receipt where cast(request as text)='4:demobetween'")  # so that it can be used again
        db.commit()
        db.close()
        return p.returncode, p.stdout, p.stderr

    aborted = "rkb-bib: the bibliography changed during the export, nothing was written, run it again\n"
    for revision, (form, title) in enumerate((("csl-json", "Work 999"), ("bibtex", "Work 000")), 1):
        assert interrupted(form, title=title, body={"csl": dict(type="document", title=title)}, uid=shelf[0]["uid"],
                           expected=revision) == (1, "", aborted)
    # What an export does not show may change.
    code, out, err = interrupted("csl-json", kind="note", title="Aside")
    assert (code, err) == (0, "") and [x["title"] for x in json.loads(out)] == [f"Work {i:03}" for i in range(100)]
    print("PASS older ids, unusable items, works with many PDFs, and exports that are whole or not made")
    for server in servers:
        server.process.stdin.close()
        assert server.process.wait(PATIENCE) == 0 and server.process.stderr.read() == b""
        server.process.stdout.close()
