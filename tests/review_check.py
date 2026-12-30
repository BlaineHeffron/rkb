"""Run with python3 -I -B tests/review_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

exe, queue = sys.argv[1:3]
tools = Path(__file__).resolve().parents[1] / "tools"
PATIENCE = 60


def start(*access):
    """Serve the store with a real queue, every project held."""
    server = subprocess.Popen([queue, "--store", store, "--socket-dir", store.with_suffix(".run"), "--peer-uid",
                               str(os.getuid()), *access], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert server.stdout.readline().strip() == "ready, every project is held"
    return server, ["--socket", store.with_suffix(".run") / "queue.sock"]


def tell(command, answer):
    server.stdin.write(command + "\n")
    server.stdin.flush()
    assert server.stdout.readline().strip() == answer


def stop():
    tell("stop", "stopped")
    assert server.wait(PATIENCE) == 0


def cli(*args, data=None):
    """Use the store itself, only while no queue runs."""
    return json.loads(subprocess.check_output([exe, "--store", store, *args], input=json.dumps(data).encode(),
                                              timeout=PATIENCE))


def adapter(*args, **options):
    given = connection if connection[0] == "--socket" else []
    return subprocess.run([*args, *given, "--project", "demo"] + options.pop("more", []), capture_output=True,
                          text=True, timeout=PATIENCE, env=dict(clean, RKB_HOME=str(store)), **options)


def attempt(name, **arguments):
    """Call rkb-mcp as another agent would, over the same connection."""
    message = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="rkb_" + name, arguments=arguments))
    done = adapter(tmp / "rkb-mcp", more=["--allow-write"], input=json.dumps(message) + "\n")
    result = json.loads(done.stdout)["result"]
    return not result.get("isError"), result["content"][0]["text"]


def tool(name, **arguments):
    ok, text = attempt(name, **arguments)
    assert ok, text
    return json.loads(text)


def add(name, **record):
    receipt, = tool("write", request_id=name, record=record)
    return receipt


def run(*args, ok=True, project="demo"):
    done = subprocess.run([tmp / "rkb-review", *connection, "--project", project, *args], env=clean,
                          capture_output=True, text=True, timeout=PATIENCE)
    assert (done.returncode == 0) == ok and "Traceback" not in done.stderr, (done.stderr, done.stdout)
    rows = [json.loads(line) for line in done.stdout.splitlines()]
    return rows if ok else (done.stderr, rows)


def plan(rows, *options, batch="audit-01"):
    path = tmp / "rows"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return run("plan", path, "--batch", batch, *options)[0]


def unplanned(why, rows, *options):
    path = tmp / "rows"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    error, out = run("plan", path, "--batch", "audit-01", *options, ok=False)
    assert why in error and out == [], error


def apply(doc, *allow, **options):
    path = tmp / "plan"
    path.write_text(json.dumps(doc))
    return run("apply", path, *(allow or ["--allow-write"]), **options)


def refused(why, doc, *allow, **options):
    error, out = apply(doc, *allow, ok=False, **options)
    assert why in error, error
    return out


def record(key, kind, rel, parent, **body):
    pin = dict(rel=rel, key=parent)
    return dict(key=key, record=dict(kind=kind, title=key, text="Invented text", body=body, pins=[pin]))


def outgoing(ref):
    return [link for link in tool("links", uid=ref["uid"]) if link["direction"] == "out"]


def size():
    return len(tool("list", project="demo", limit=50))


paper = dict(title="A fictional survey", id="doi:10.5555/EXAMPLE", year=2022, authors=["R. Demo", "Team"],
             url="https://example.org/survey")
generic = dict(kind="work", title=paper["title"], text="index", body=paper)
preprint = dict(title="Invented preprint", id="arXiv:2101.12345v2", authors=["Team"], year=2021)
reviewed = [dict(paper, id="https://doi.org/10.5555/example", locator=f"p. {n}", access="full text", claim=f"Claim {n}",
                 limitation="synthetic") for n in (1, 2)]


def planning():
    """Metadata, identity and conflicts. Nothing here may write."""
    row, = run("inventory")
    assert row["entry"] is None and row["missing"] == ["author", "issued", "DOI/arXiv"]
    assert row["identifiers"] == [["doi", "10.5555/example"]]
    before = size()
    doc = plan(reviewed, "--sources-only", "--existing-only")
    assert len(doc["rows"]) == 1 and doc["rows"][0]["binding"] == dict(action="describe", work=w)
    assert not any(word in json.dumps(doc) for word in ("Claim", "p. 1", "synthetic"))
    source = doc["rows"][0]["source"]
    for why, change in [("authors", dict(authors=[])), ("year", dict(year=True)), ("year", dict(year="2022")),
                        ("different title", dict(title="Other title")), ("title-only", dict(id="10.5555/different")),
                        ("conflicting", dict(doi="10.5555/other")), ("identity", dict(id="unknown:1")),
                        ("stored year", dict(year=2021)), ("stored authors", dict(authors=["Team", "R. Demo"])),
                        ("would hide", dict(url=None)),
                        ("stored URL", dict(url="https://example.org/moved"))]:
        unplanned(why, [dict(source, **change)], "--sources-only")
    unplanned("conflicting arXiv versions", [dict(preprint, url="https://arxiv.org/abs/2101.12345v1")],
              "--sources-only")
    unplanned("no existing work", [preprint], "--sources-only", "--existing-only")
    for field in ("url", "venue", "citation-key", "type", "id"):
        for value in (0, False, [], {}):
            unplanned("must be text", [dict(meta("Typed", "-", doi="10.5555/typed"), **{field: value})], "--sources-only")
    unplanned("missing record", [dict(key="x", use=other)])
    unplanned("stale reference", [dict(key="x", use=dict(w, revision=2))])
    assert size() == before
    return source


def importing(source):
    """A graph in parts: a real failure after some rows, then a retry, a replay and changed requests."""
    links = outgoing(old)
    rows = [dict(key="w", source=source), dict(key="p", source=preprint), dict(key="old", use=old),
            record("excerpt", "passage", "quotes", "w", locator="p. 4", access="full text"),
            record("claim", "claim", "basis", "excerpt", limitation="illustration"),
            record("check", "check", "checks", "claim", outcome="cannot_assess"),
            record("synthesis", "note", "context", "check", verdict="insufficient evidence")]
    rows[-1]["record"]["pins"].extend(dict(rel="context", key=k) for k in ("p", "old"))
    newer = dict(preprint, id="https://arxiv.org/pdf/2101.12345v3.pdf")
    for why, row in [("duplicate source", dict(key="p2", source=newer)),
                     ("locator", record("bad", "claim", "basis", "w")),
                     ("earlier", record("bad", "note", "context", "no")),
                     ("locator", record("bad", "passage", "quotes", "w")),
                     ("outcome", record("bad", "check", "checks", "claim")), ("two keys", dict(key="again", use=w))]:
        unplanned(why, rows + [row])
    doc, before = plan(rows), size()
    refused("--allow-write", doc, "--")
    refused("--allow-write", doc, "--allow")
    refused("wrong plan", dict(doc, project="other"))
    assert size() == before

    # Only the store itself refuses a NUL inside a body, so this stops after four rows.
    broken = json.loads(json.dumps(doc))
    broken["rows"][4]["record"]["body"]["limitation"] = "\0"
    prefix = refused("not a rollback", broken)
    assert [r["key"] for r in prefix] == ["w", "p", "old", "excerpt"] and size() == before + 3
    assert prefix[0]["target"] == w and prefix[0]["receipt"] != w and prefix[2]["receipt"] is None
    assert refused("not a rollback", broken) == prefix and size() == before + 3
    result = apply(doc)
    assert result[:4] == prefix and [r["key"] for r in result] == [r["key"] for r in rows]
    assert apply(doc) == result and size() == before + 6

    # The work and what pinned it before are as they were. Only its description is new.
    assert tool("show", uid=w["uid"])[0]["body"] == paper and outgoing(old) == links
    entry, = tool("bib", project="demo", find="10.5555/example")
    assert dict(uid=entry["uid"], revision=entry["revision"]) == w and entry["entry"] == prefix[0]["receipt"]
    assert entry["csl"]["issued"] == {"date-parts": [[2022]]}
    assert entry["csl"]["author"] == [{"literal": a} for a in paper["authors"]]

    # A new plan of the same batch finds the entries, and still gets the same records.
    again = plan(rows)
    assert [r["binding"]["action"] for r in again["rows"][:2]] == ["reuse", "reuse"]
    assert [r["target"] for r in apply(again)] == [r["target"] for r in result] and size() == before + 6
    unplanned("arXiv version differs", [dict(preprint, id="arXiv:2101.12345v3")], "--sources-only")
    changed = json.loads(json.dumps(doc))
    changed["rows"][-1]["record"]["text"] += " changed"
    assert refused("reused with different data", changed) == result[:-1]
    changed = json.loads(json.dumps(doc))
    changed["rows"][0]["source"]["venue"] = "Elsewhere"
    assert refused("differs", changed) == [] and size() == before + 6

    for form in ("csl-json", "bibtex"):
        done = adapter(tmp / "rkb-bib", "export", form, "--")
        assert done.returncode == 0 and all(x in done.stdout for x in ("10.5555/example", "2022", "R. Demo", "Team"))
    return doc, result


def provenance(doc, result):
    """Stale evidence is reported, and never replaced by its newer revision."""
    top = result[-1]["target"]["uid"]
    traced = {r["uid"]: r for r in run("trace", top)}
    assert set(traced) == {r["target"]["uid"] for r in result}
    assert traced[old["uid"]]["warnings"] == ["missing_locator", "missing_access"]
    excerpt = traced[result[3]["target"]["uid"]]
    assert (excerpt["locator"], excerpt["access"], excerpt["warnings"]) == ("p. 4", "full text", [])
    assert not any(link["stale"] for r in traced.values() for link in r["links"])
    add("edit", kind="claim", title="Old", text="Revised", uid=old["uid"], expected=1, pins=[dict(w, rel="basis")])
    before = size()
    assert refused("stale reference", doc) == [] and size() == before
    traced = {r["uid"]: r for r in run("trace", top)}
    assert old["uid"] not in traced and traced[top]["warnings"] == ["stale_links"]
    link, = [x for x in traced[top]["links"] if x["stale"]]
    assert (link["uid"], link["revision"], link["direction"]) == (old["uid"], 1, "out")
    report = apply(plan([dict(key="w", use=w)], batch="audit-02"))
    assert [r["record"] for r in report[1:]] == [w["uid"]] and report[1]["stale"] == 1

    # A stored row that was revised since is not used at its old revision, nor at the new one.
    rows = [dict(key="n", record=dict(kind="note", title="Aside", text="First", body={}, pins=[])),
            record("m", "note", "context", "n")]
    late = plan(rows, batch="audit-03")
    note = apply(dict(late, rows=late["rows"][:1]))[0]["target"]
    add("aside", kind="note", title="Aside", text="Second", uid=note["uid"], expected=1)
    before = size()
    assert refused("replayed receipt", late) == [] and size() == before


def descriptions():
    """An entry that someone else adds, or that describes an earlier revision, is not taken over."""
    legacy = dict(title="Another invention", id="10.5555/another", authors=["Team"], year=2020)
    ref = add("late", kind="work", title=legacy["title"], text="x", body=legacy)
    doc = plan([legacy], "--sources-only", batch="audit-04")
    entry = dict(title=legacy["title"], type="document", author=[{"literal": "Team"}], DOI=legacy["id"],
                 issued={"date-parts": [[2020]]})
    note, = tool("cite", request_id="elsewhere", entry=entry, about=ref)
    before = size()
    assert refused("already has an entry", doc) == []
    again = plan([legacy], "--sources-only", batch="audit-04")
    assert again["rows"][0]["binding"] == dict(action="reuse", work=ref, entry=note)
    assert apply(again)[0]["receipt"] is None and size() == before
    add("later", kind="work", title=legacy["title"], text="y", body=legacy, uid=ref["uid"], expected=1)
    unplanned("older revision", [legacy], "--sources-only")
    refused("older revision", again)
    assert next(b for b in run("inventory") if b["work"]["uid"] == ref["uid"])["outdated"]
    # Renewing the description on purpose settles it.
    tool("cite", request_id="renewed", entry=entry, about=dict(ref, revision=2), uid=note["uid"], expected=1)
    assert plan([legacy], "--sources-only")["rows"][0]["binding"]["work"] == dict(ref, revision=2)


def versions():
    """All versions are one work, but a stored version is never replaced or lost, wherever it was given."""
    link = "https://doi.org/10.48550/arXiv.2102."
    for n, stored in enumerate((dict(id="arXiv:2102.00000v2"), dict(id=link + "00001v2"),
                                dict(id="arXiv:2102.00002", url="https://arxiv.org/abs/2102.00002v2"))):
        body = dict(stored, title=f"Versioned {n}", authors=["Team"], year=2021)
        ref = add(f"versioned-{n}", kind="work", title=body["title"], text="x", body=body)
        row = next(b for b in run("inventory") if b["work"] == ref)
        assert row["arxiv_versions"] == ["v2"] and ["arxiv", f"2102.0000{n}"] in row["identifiers"]
        for other in ("v3", ""):
            changed = {k: v.replace("v2", other) if k in stored else v for k, v in body.items()}
            unplanned("conflicting" if n == 1 else "arXiv version", [changed], "--sources-only", "--existing-only")
        doc = plan([body], "--sources-only", "--existing-only", batch=f"versioned-{n}")
        assert doc["rows"][0]["binding"] == dict(action="describe", work=ref)
        # A plan changed by hand is held to the same rule.
        bent = json.loads(json.dumps(doc).replace("v2", "v3"))
        assert refused("conflicting" if n == 1 else "arXiv version", bent) == []
        apply(doc)
        entry, = tool("bib", project="demo", find=ref["uid"])
        assert entry["csl"]["arXiv"] == f"2102.0000{n}v2"
    # One without a version may gain one. An arXiv DOI must agree with the rest of its row.
    plain = dict(title="Unversioned", id="arXiv:2102.00009", authors=["Team"], year=2021)
    add("unversioned", kind="work", title=plain["title"], text="x", body=plain)
    assert plan([dict(plain, id=plain["id"] + "v1")], "--sources-only")["rows"][0]["binding"]["action"] == "describe"
    unplanned("conflicting arXiv versions", [dict(plain, id=plain["id"] + "v1", doi=link + "00009v2")],
              "--sources-only")


def database(work):
    """Do what no command does: count every revision, or add works as an import of an earlier version left them."""
    db = sqlite3.connect(store / "store.db", isolation_level=None)
    db.execute("pragma foreign_keys=on")
    db.execute("begin")
    result = work(db)
    db.execute("commit")
    db.close()
    return result


def stored():
    return database(lambda db: db.execute("select count(*) from revision").fetchone()[0])


def imported(title, body):
    def work(db):
        name, = db.execute("select 'item-' || count(*) from record").fetchone()
        number = db.execute("insert into record(project,kind,origin,external) values('demo','work','zotero',?)",
                            (name,)).lastrowid
        db.execute("insert into revision(id,n,title,text,body) values(?,1,?,'x',?)",
                   (number, title, body if isinstance(body, str) else json.dumps(body)))
        return dict(uid=db.execute("select uid from record where id=?", (number,)).fetchone()[0], revision=1)
    return database(work)


def meta(title, id, **more):
    return dict(dict(title=title, id=id, authors=["Team"], year=2020), **more)


def damaged():
    """A malformed work is flagged and refused where it matters, and stops nothing else."""
    shapes = [dict(issued={"date-parts": [[]]}), dict(issued={"date-parts": 5}), dict(issued=None), dict(issued="2020"),
              dict(issued=""), dict(title=None), dict(title=5), dict(title=["Damaged"]), dict(author="Team"),
              {"citation-key": 7}, dict(arXiv="pubmed/1234567"), dict(URL=False)]
    refs = [imported(f"Damaged {n}", dict(csl={"type": "book", "title": f"Damaged {n}", "DOI": f"10.5555/damaged.{n}",
                                               **shape})) for n, shape in enumerate(shapes)]
    # Numbers that Python cannot write, and half a character.
    for n, value in enumerate(("1e999", "9" * 5000, '"\\ud800"')):
        imported(f"Odd {n}", '{"csl":{"title":"Odd %d","DOI":"10.5555/odd.%d","volume":%s}}' % (n, n, value))
    hidden = imported("Unclear", dict(DOI="see 10.5555/Unclear or arXiv:2103.00001v2"))
    imported("Listed", dict(csl="none", arxiv=2103.00002, id="10.5555/listed"))
    before, books = stored(), {b["work"]["uid"]: b for b in run("inventory")}
    for n, (ref, shape) in enumerate(zip(refs, shapes)):
        book, (field,) = books[ref["uid"]], shape
        assert book["malformed"] == shape and book["title"] == f"Damaged {n}", book
        assert ["doi", f"10.5555/damaged.{n}"] in book["identifiers"] and len(book["identifiers"]) == 1
        assert field not in ("title", "author", "issued") or field in book["missing"]
        unplanned("malformed fields", [meta(f"Damaged {n}", f"10.5555/damaged.{n}")], "--sources-only")
        if field == "title":
            unplanned("title-only", [meta(f"Damaged {n}", "10.5555/elsewhere")], "--sources-only")
    assert set(next(b for b in books.values() if b["title"] == "Listed")["malformed"]) == {"csl", "arxiv"}
    for identity in ("10.5555/unclear", "arXiv:2103.00001", "arXiv:2103.00002"):
        unplanned("malformed field", [meta("Clear", identity)], "--sources-only")
    assert list(books[hidden["uid"]]["malformed"]) == ["DOI"]
    assert plan([meta("Clear", "10.5555/uncl")], "--sources-only")["rows"][0]["binding"] == {"action": "create"}
    assert stored() == before

    # Without a title of its own, a work goes by that of its record. A blank URL is none, but does not hide another.
    bare = imported("Bare", dict(csl=dict(DOI="10.5555/bare")))
    empty = imported("Empty", dict(id="10.5555/empty", url=" "))
    doc = plan([meta("Bare", "10.5555/bare"), meta("Empty", "10.5555/empty")], "--sources-only", batch="audit-05")
    assert [r["binding"] for r in doc["rows"]] == [dict(action="describe", work=ref) for ref in (bare, empty)]
    assert [r["target"] for r in apply(doc)] == [bare, empty]
    imported("Covered", dict(id="10.5555/covered", URL="", url="https://example.org/covered"))
    unplanned("would hide", [meta("Covered", "10.5555/covered")], "--sources-only")
    unplanned("stored URL", [meta("Covered", "10.5555/covered", url="https://example.org/")], "--sources-only")
    assert plan([meta("Covered", "10.5555/covered", url="https://example.org/covered")], "--sources-only")

    # What an entry hides of an imported work still identifies it.
    own = imported("Overlaid", dict(csl=dict(title="Overlaid", DOI="10.5555/overlaid", arXiv="2103.00003v2")))
    tool("cite", request_id="overlay", entry=dict(title="Overlaid", DOI="10.5555/overlaid"), about=own)
    book = next(b for b in run("inventory") if b["work"] == own)
    assert "arXiv" not in book["csl"] and book["arxiv_versions"] == ["v2"] and book["malformed"] == {}
    assert book["identifiers"] == [["arxiv", "2103.00003"], ["doi", "10.5555/overlaid"]]
    unplanned("different title", [meta("New name", "arXiv:2103.00003v2")], "--sources-only")


def numbers():
    """Only what is known to be an arXiv number is one, in new metadata and in stored works."""
    known = (("hep-th/9901001v2", "hep-th/9901001", "v2"), ("math.GT/0309136", "math/0309136", None),
             ("arXiv:cond-mat.str-el/9901002v1", "cond-mat/9901002", "v1"), ("0704.0001", "0704.0001", None),
             ("https://arxiv.org/abs/q-alg/9501001v3", "q-alg/9501001", "v3"), ("2104.12345v12", "2104.12345", "v12"),
             ("https://doi.org/10.48550/arXiv.2104.00001", "2104.00001", None), ("math/0703001v2", "math/0703001", "v2"),
             ("physics.flu-dyn/0612001v1", "physics/0612001", "v1"), ("arXiv:math.unknown/9901003", "math/9901003", None))
    others = ("pubmed/1234567", "PubMed/9901001", "dataset/2104001", "math/9913001", "1234.5678", "2104.1234", "0704.00001",
              "cs.not-an-archive/9901001", "math.unknown/9901001", "hep-th.GT/9901001", "math/0704001", "math/0712001",
              "0701.0001", "0703.0001")
    refs = [add(f"number-{n}", kind="work", title=f"Numbered {n}", text="x", body=dict(id=text))
            for n, text in enumerate([text for text, _, _ in known] + list(others))]
    books = {b["work"]["uid"]: b for b in run("inventory")}
    doc = plan([meta(f"Numbered {n}", text) for n, (text, _, _) in enumerate(known)], "--sources-only", batch="numbers")
    assert [r["binding"] for r in doc["rows"]] == [dict(action="describe", work=ref) for ref in refs[:len(known)]]
    apply(doc)
    for ref, (text, number, version) in zip(refs, known):
        book = books[ref["uid"]]
        assert ["arxiv", number] in book["identifiers"] and book["arxiv_versions"] == [version] * bool(version), book
        entry, = tool("bib", project="demo", find=ref["uid"])
        assert entry["csl"]["arXiv"] == number + (version or "")
        assert tool("show", uid=ref["uid"])[0]["body"] == dict(id=text)
    for n, text in enumerate(others, len(known)):
        assert books[refs[n]["uid"]]["identifiers"] == []
        unplanned("identity", [meta(f"Numbered {n}", text)], "--sources-only")
    # Another identifier still counts, and the title finds the work.
    unplanned("title-only", [meta(f"Numbered {n}", text, doi="10.5555/generic")], "--sources-only")
    unplanned("invalid identifier", [meta("Generic", "10.5555/generic", arxiv="pubmed/1234567")], "--sources-only")
    assert plan([meta("Field", None, arxiv="2104.00009v2")], "--sources-only")["rows"][0]["binding"]["action"] == "create"


def conflicts():
    """What RKB would refuse half way is refused before the first row, and a retry is not a conflict."""
    def keyed(name, key, **more):
        return meta(name, "10.5555/" + name.lower(), **{"citation-key": key}, **more)

    first, second = keyed("Keyed-A", "Key2020"), keyed("Keyed-B", "Other2020")
    before = stored()
    unplanned("duplicate citation key", [first, dict(second, **{"citation-key": "kEY2020"})], "--sources-only")
    for name in ("Shared-1", "Shared-2"):  # RKB gives neither as key
        imported(name, dict(csl={"type": "book", "title": name, "citation-key": "Shared"}))
    unplanned("citation key", [first, dict(second, **{"citation-key": "shared"})], "--sources-only")
    # RKB compares a key that is not text as SQLite writes it. The newest of these is found first.
    def scalar(n, value):
        title = f"Scalar {9 - n}"
        return imported(title, '{"csl":{"type":"book","title":"%s","citation-key":%s}}' % (title, value))["uid"]

    def taken(uid, key):
        unplanned(f"work {uid} has this citation key", [first, dict(second, **{"citation-key": key})], "--sources-only")
        ok, text = attempt("cite", request_id="taken-" + uid, entry={"title": "Scalar", "citation-key": key})
        assert not ok and "DUPLICATE citation key" in text, (key, text)

    words = scalar(0, '"1e999"')
    assert plan([dict(second, **{"citation-key": "Inf"})], "--sources-only")["rows"][0]["binding"] == {"action": "create"}
    scalars = (("0", "0"), ("false", "0"), ("true", "1"), ("2020", "2020"), ("1.5", "1.5"), ("1e20", "1.0e+20"),
               ("1e999", "Inf"), ("9" * 5000, "Inf"), ("-1e999", "-Inf"))
    for n, (value, key) in enumerate(scalars, 1):
        taken(scalar(n, value), key)
    taken(words, "1e999")  # the text, not the number
    before += 3 + len(scalars)
    rows = [dict(key="a", source=first), dict(key="b", source=second), record("n", "note", "context", "a", x="\0")]
    doc = plan(rows, batch="audit-06")
    bent = json.loads(json.dumps(doc))
    bent["rows"][1]["source"]["citation-key"] = "KEY2020"
    assert refused("duplicate citation key", bent) == [] and stored() == before
    prefix = refused("not a rollback", doc)
    assert [r["key"] for r in prefix] == ["a", "b"] and stored() == before + 2
    # The stored rows have their own keys, and the same plan or a new one gives the same receipts or works.
    assert refused("not a rollback", doc) == prefix and stored() == before + 2
    rows[2]["record"]["body"] = {}
    again = plan(rows, batch="audit-06")
    assert [r["binding"]["action"] for r in again["rows"][:2]] == ["reuse", "reuse"]
    assert [r["target"] for r in apply(again)[:2]] == [r["target"] for r in prefix] and stored() == before + 3
    # Another work can take the key after the plan.
    late = plan([meta("Filled", "10.5555/filled"), keyed("Keyed-C", "Late2020")], "--sources-only", batch="audit-07")
    tool("cite", request_id="taker", entry={"title": "Taker", "citation-key": "LATE2020"})
    before = stored()
    assert refused("citation key", late) == [] and stored() == before

    # Two works of one title: RKB takes them for one, unless something tells them apart.
    twins = [add(f"same-{n}", kind="work", title="Same name", text="x", body=dict(id=f"10.5555/same.{n}")) for n in (1, 2)]
    fresh, same = meta("Fresh", "10.5555/fresh"), [meta("Same name", f"10.5555/same.{n}") for n in (1, 2)]
    before = stored()
    unplanned("same title", [fresh, same[0]], "--sources-only")
    assert stored() == before
    tool("cite", request_id="apart", entry=dict(title="Same name"), about=twins[1], distinct_from=[twins[0]["uid"]])
    apply(plan([same[0]], "--sources-only", batch="audit-08"))

    # A description also has a pin, so it may be too large where a new work is not.
    add("large", kind="work", title="Long", text="x", body=dict(id="10.5555/long"))
    csl = {"title": "Long", "type": "document", "author": [{"literal": "Team"}], "issued": {"date-parts": [[2020]]},
           "DOI": "10.5555/long", "container-title": ""}
    note = dict(kind="note", title="Long", text="Team (2020). Long. . doi:10.5555/long", body=dict(csl=csl),
                pins=[dict(rel="context", uid="0" * 32, revision=1)])
    most = (1_048_576 - len(json.dumps(note))) // 2  # the venue is also in the text
    before = stored()
    unplanned("too large", [fresh, meta("Long", "10.5555/long", venue="v" * (most + 1))], "--sources-only")
    assert stored() == before
    doc = plan([fresh, meta("Long", "10.5555/long", venue="v" * most)], "--sources-only", batch="audit-09")
    assert len(apply(doc)) == 2


def paging():
    """More works and links than one page has, on every page."""
    before = len(run("inventory"))
    for n in range(60):
        add(f"many-{n}", kind="work", title=f"Filler {n:02}", text="x", body=dict(id=f"10.5555/filler.{n}"),
            pins=[dict(w, rel="context")])
    # Six of these together exceed the 2 MiB that one result of the queue may have.
    for n in range(6):
        tool("cite", request_id=f"large-{n}", entry=dict(title=f"Large {n}", abstract="x" * 400_000))
    books = run("inventory")
    assert len(books) == len({b["work"]["uid"] for b in books}) == before + 66
    source = dict(title="Filler 59", id="10.5555/filler.59", authors=["Team"], year=2020)
    assert plan([source], "--sources-only")["rows"][0]["binding"]["action"] == "describe"
    row, = run("trace", w["uid"])
    assert sum(x["direction"] == "in" for x in row["links"]) >= 60
    add("twin", kind="work", title="Filler 59", text="x", body=dict(url="https://doi.org/10.5555/FILLER.59"))
    unplanned("ambiguous", [source], "--sources-only")


with tempfile.TemporaryDirectory() as folder:
    tmp = Path(folder)
    clean = {"PATH": os.defpath, "TMPDIR": folder}  # SQLite sorts large entries in a temporary file
    for name in ("rkb-mcp", "rkb-review", "rkb-bib"):
        shutil.copy(tools / name, tmp / name)
    shutil.copy(exe, tmp / "rkb")
    for mode in ("direct", "queue"):
        store = tmp / mode
        connection = ["--store", store]
        cli("init")
        w, = cli("write", "work", data=dict(generic, project="demo"))
        other, = cli("write", "other", data=dict(generic, project="other"))
        old, = cli("write", "old", data=dict(project="demo", kind="claim", title="Old", text="As before",
                                              pins=[dict(w, rel="basis")]))
        if mode == "queue":
            server, connection = start("--write", "demo", "--read", "other")
            assert run("inventory", ok=False)[1] == []  # held
            tell("open demo", "open demo")
        doc, result = importing(planning())
        print(f"PASS {mode}: planning without writes, partial failure, retry, changed requests and both exports")
        provenance(doc, result)
        descriptions()
        versions()
        damaged()
        numbers()
        conflicts()
        print(f"PASS {mode}: malformed works, arXiv numbers, and conflicts refused before the first row")
        paging()
        print(f"PASS {mode}: stale provenance without rebinding, ambiguous works and paging")
        if mode == "queue":
            # The service decides what may be written, whatever the caller allows itself.
            tell("open other", "open other")
            assert len(run("inventory", project="other")) == 1
            wrong = dict(project="other", batch="audit-01", rows=[dict(key="x", use=other)])
            assert refused("scope unavailable", wrong, project="other") == []
            assert run("inventory", ok=False, project="absent")[1] == []
            busy, connection = connection, ["--store", store]
            assert "store busy" in run("inventory", ok=False)[0]
            tell("hold demo", "drained demo")
            connection = busy
            assert refused("scope unavailable", doc) == []
            stop()
        else:
            assert run("inventory", ok=False, project="absent")[1] == []
        assert len(cli("list", "other", "-", "50")) == 1 and cli("doctor")[0]["integrity"] == "ok"
    print("PASS held, read-only, unknown and busy scopes are refused")
