"""Run with python3 -I -B tests/review_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue."""
import json
import os
from pathlib import Path
import shutil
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


def tool(name, **arguments):
    """Call rkb-mcp as another agent would, over the same connection."""
    message = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="rkb_" + name, arguments=arguments))
    done = adapter(tmp / "rkb-mcp", more=["--allow-write"], input=json.dumps(message) + "\n")
    result = json.loads(done.stdout)["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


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


def paging():
    """More works and links than one page has, on every page."""
    for n in range(60):
        add(f"many-{n}", kind="work", title=f"Filler {n:02}", text="x", body=dict(id=f"10.5555/filler.{n}"),
            pins=[dict(w, rel="context")])
    # Six of these together exceed the 2 MiB that one result of the queue may have.
    for n in range(6):
        tool("cite", request_id=f"large-{n}", entry=dict(title=f"Large {n}", abstract="x" * 400_000))
    books = run("inventory")
    assert len(books) == len({b["work"]["uid"] for b in books}) == 73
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
