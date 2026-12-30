"""Run with python3 -I -B skills/rkb-claim-audit/tests/check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue [CADRE_DOC].

Runs the walkthrough and the checked acceptance cases with the real programs on synthetic stores in a temporary directory.
With CADRE_DOC, Cadre's docs/mcp-servers.md, it also compares the names of Cadre that the skill uses.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[1]
DOCS = {p.name: p.read_text() for p in (SKILL / "SKILL.md", *sorted((SKILL / "references").glob("*.md")))}
CODES = {"rkb_project_unmapped", "rkb_write_needs_queue", "rkb_scope_unverified", "mcp_server_unconfigured",
         "rkb_not_configured", "rkb_store_missing", "rkb_project_map_invalid"}
CADRE = CODES | {"ensure_rkb_project", "already_mapped", "papers-rkb", "papers-rkb-write", "rkb-write", "paper-search",
                 "CADRE_RKB_HOME", "workDir", "checkouts"}
CLAIM = "Coating Q7 halves the drift of sensor S1 at 20 C."


class Server:
    """An MCP client of one rkb-mcp."""
    def __init__(self, *args, home=None):
        env = {"PATH": os.environ["PATH"], **({"RKB_HOME": str(home)} if home else {})}
        self.p = subprocess.Popen([str(BIN / "rkb-mcp"), *args], env=env, text=True, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def ask(self, method, params):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def tools(self):
        return {t["name"]: t["inputSchema"]["properties"] for t in self.ask("tools/list", {})["result"]["tools"]}

    def raw(self, tool, **arguments):
        result = self.ask("tools/call", {"name": tool, "arguments": arguments})["result"]
        return result.get("isError", False), [c["text"] for c in result["content"]]

    def __call__(self, tool, **arguments):
        failed, texts = self.raw(tool, **arguments)
        assert not failed, texts
        return json.loads(texts[0])

    def refused(self, tool, **arguments):
        failed, texts = self.raw(tool, **arguments)
        assert failed, texts
        return texts[0]

    def close(self):
        self.p.stdin.close()
        self.p.wait(10)
        self.p.stdout.close()


def cli(store, *args, data=None):
    return subprocess.run([str(BIN / "rkb"), "--store", str(store), *args], input=data, capture_output=True, text=True,
                          timeout=10)


def pages(server, tool, limit=50, **arguments):
    """Every row, as the skill says to page."""
    found = []
    while True:
        part = server(tool, limit=limit, offset=len(found), **arguments)
        found += part
        if len(part) < limit:
            return found


def record(kind, title, text, pins=(), **more):
    return dict(kind=kind, title=title, text=text, pins=[dict(rel=r, uid=u, revision=n) for r, u, n in pins], **more)


def trace(server, start, skip=lambda uid, link: False):
    """What the skill's traversal reads, by UID, and whether it left anything out. At a limit it takes no further records,
    but reads those it has. skip leaves out links."""
    seen, layer, cut = {start}, [start], False
    for step in range(4):
        following = []
        for uid in layer:
            kind = server("rkb_show", uid=uid)[0]["kind"]
            follow = {("out", "basis"), ("out", "quotes"), ("in", "basis"), ("in", "checks"), ("in", "context")}
            follow |= {("out", "checks")} if kind == "check" else set()
            follow |= {("out", "context")} if kind in ("check", "note") else set()
            follow |= {("in", "quotes")} if kind == "work" else set()
            for link in pages(server, "rkb_links", uid=uid):
                if link["uid"] in seen or (link["direction"], link["relation"]) not in follow or skip(uid, link):
                    continue
                if step == 3 or len(seen) == 100:
                    cut = True
                    continue
                seen.add(link["uid"])
                following.append(link["uid"])
        layer = following
    return seen, cut


def audits(server, claim, target=None, project="demo"):
    """Earlier audits of this claim, by the rules of the skill. target is the claim record, if there is one."""
    found, phrase = [], "Claim: " + claim
    if len(phrase) > 500:
        phrase = phrase[:501].rsplit(" ", 1)[0]
    for hit in pages(server, "rkb_search", project=project, phrase=phrase):
        shown = server("rkb_show", uid=hit["uid"])[0]
        if (shown["kind"] == ("check" if target else "note") and shown["origin"] == "local"
                and shown["text"].splitlines()[:2] == ["RKB claim audit v1", "Claim: " + claim]
                and (not target or target in [x["uid"] for x in pages(server, "rkb_links", uid=hit["uid"])
                                              if (x["direction"], x["relation"]) == ("out", "checks")])):
            found.append(hit["uid"])
    return found


def documents():
    text = "\n".join(DOCS.values())
    server = Server("--project", "demo", "--allow-write", home=STORE)
    known = set(server.tools())
    server.close()
    used = set(re.findall(r"\b(?:ensure_|mcp_)?rkb_\w+|\bmcp_\w+", text)) - {"rkb_"}
    assert not used - known - CADRE, used - known - CADRE
    assert set(re.findall(r"\bsearch_\w+", text)) == {"search_papers", "search_local"}
    assert not re.search(r"\b(?:zotero|nodus)_\w+|/home/", text)
    for name, content in DOCS.items():
        folder = SKILL if name == "SKILL.md" else SKILL / "references"
        for target, anchor in re.findall(r"\]\(([^)#\s]*)#?([^)\s]*)\)", content):
            path = (folder / target).resolve() if target else folder / name
            heads = {re.sub(r"[^\w -]", "", h).lower().replace(" ", "-")
                     for h in re.findall(r"^#+ (.+)$", path.read_text(), re.M)}
            assert not anchor or anchor in heads, (name, target, anchor)
    if len(sys.argv) > 3:
        source = Path(sys.argv[3]).read_text()
        absent = {name for name in CADRE if name not in source}
        assert not absent, absent
        return "documents, with Cadre's names"
    return "documents, without Cadre's names"


def walkthrough():
    """Run the documented calls as they stand. The answers are compared with what the text says about them."""
    server, uids, answers = Server("--project", "demo", "--allow-write", home=STORE), {}, []
    for block in re.findall(r"```json\n(.*?)```", DOCS["walkthrough.md"], re.S):
        for line in block.splitlines():
            step = json.loads(re.sub(r"<([\w-]+)>", lambda m: uids[m[1]], line))
            failed, texts = server.raw(step["tool"], **step["arguments"])
            assert not failed, (line, texts)
            answers.append(texts)
            if "request_id" in step["arguments"]:
                uids[step["arguments"]["request_id"]] = json.loads(texts[0])[0]["uid"]
    (projects, found, *shown, up, middle, down, a, b, earlier) = (json.loads(x[0]) for x in answers[3:14])
    assert [x[0]["uid"] for x in shown] == [uids["seed-1"], uids["seed-2"], uids["seed-3"]]
    assert [(x["direction"], x["relation"], x["uid"]) for x in down] == [("in", "quotes", uids["seed-2"])]
    stored = [json.loads(x[0])[0] for x in answers[15:20:2]]  # each write is read back
    assert [x["uid"] for x in stored] == [uids["ca-demo-1"], uids["ca-demo-2"], uids["ca-demo-3"]]
    quoted = re.findall(r'"([^"]+)"', stored[2]["text"])
    assert quoted == [shown[1][0]["text"], stored[1]["text"]]  # all quotations were read with rkb_show
    assert [p["project"] for p in projects] == ["demo"] and len(found) == 3
    assert [(x["direction"], x["relation"], x["uid"]) for x in up] == [("out", "basis", uids["seed-2"])]
    assert {(x["direction"], x["relation"], x["uid"]) for x in middle} == {
        ("in", "basis", uids["seed-3"]), ("out", "quotes", uids["seed-1"])}
    assert [x["uid"] for x in a] == [uids["seed-1"]] and b == earlier == []
    exports = [(x[0], json.loads(x[1])) for x in answers[-2:]]
    assert exports[0][1]["state"] == exports[1][1]["state"] and "doi = {10.5555/synthetic.b}" in exports[1][0]
    assert exports[1][1]["missing"] == {uids["ca-demo-1"]: ["URL", "citation-key"]}

    # What a later reader finds from the claim alone, and from the claim's words.
    checks = [x for x in pages(server, "rkb_links", uid=uids["seed-3"]) if x["relation"] == "checks"]
    assert [(x["uid"], x["stale"]) for x in checks] == [(uids["ca-demo-3"], 0)]
    audit = server("rkb_show", uid=uids["ca-demo-3"])[0]
    assert audit["text"].splitlines()[:2] == ["RKB claim audit v1", "Claim: " + CLAIM]
    pins = {(x["uid"], x["revision"]) for x in pages(server, "rkb_links", uid=audit["uid"]) if x["relation"] == "context"}
    assert {(e["uid"], e["revision"]) for e in audit["body"]["evidence"]} == pins
    assert audits(server, CLAIM, uids["seed-3"]) == [audit["uid"]]

    # Case 24: work B is reached only through what the check links with context.
    assert trace(server, uids["seed-3"]) == (set(uids.values()), False)
    assert uids["ca-demo-1"] not in trace(
        server, uids["seed-3"], skip=lambda uid, x: uid == audit["uid"] and x["relation"] == "context")[0]
    server.close()
    return uids


def scope(uids):
    other = json.dumps(dict(project="other", **record("note", "Elsewhere", "drift")))
    foreign = json.loads(cli(STORE, "write", "other-1", data=other).stdout)[0]["uid"]
    server = Server("--project", "demo", home=STORE)  # cases 1 and 3
    assert set(server.tools()) == {"rkb_projects", "rkb_search", "rkb_list", "rkb_show", "rkb_links", "rkb_bib",
                                   "rkb_export", "rkb_pdf"}
    assert server.tools()["rkb_search"]["project"]["enum"] == ["demo"]
    assert server("rkb_show", uid=foreign) == server("rkb_links", uid=foreign) == []
    for tool, arguments in (("rkb_search", {"project": "other", "phrase": "drift"}),
                            ("rkb_write", {"request_id": "x", "record": record("note", "x", "x")})):
        assert "error" in server.ask("tools/call", {"name": tool, "arguments": arguments})
    server.close()
    server = Server(home=STORE)  # case 2
    assert {p["project"] for p in server("rkb_projects")} == {"demo", "other"}
    assert not {"rkb_bib", "rkb_export", "rkb_write"} & set(server.tools())
    assert "enum" not in server.tools()["rkb_search"]["project"]
    # Case 41: without rkb_bib, a work is found by its title, and rkb_show has its DOI.
    work, = server("rkb_search", project="demo", phrase="Drift of a coated invented sensor", kind="work")
    assert "10.5555/synthetic.a" in json.dumps(server("rkb_show", uid=work["uid"])[0]["body"])
    # Case 23: this server would open the foreign UID, so only the project's list can show that it does not belong.
    assert server("rkb_show", uid=foreign)[0]["project"] == "other"
    members = {x["uid"] for x in pages(server, "rkb_list", limit=2, project="demo")}
    assert foreign not in members and set(uids.values()) <= members
    server.close()


def storing(uids):
    server = Server("--project", "demo", "--allow-write", home=STORE)
    write = lambda i, r: dict(request_id=i, record=r)
    count = lambda: len(pages(server, "rkb_list", project="demo"))

    # Case 6, and a retry that lists the fields in another order.
    note = record("note", "Claim audit: only contrary", "RKB claim audit v1\nClaim: Q7 stops all drift.",
                  [("context", uids["ca-demo-2"], 1)])
    first = server("rkb_write", **write("n-1", note))
    before = count()
    assert server("rkb_write", **write("n-1", dict(reversed(note.items())))) == first
    assert server.refused("rkb_write", **write("n-1", dict(note, text="other"))) == "request id reused with different data"
    assert server("rkb_show", uid=first[0]["uid"])[0]["text"] == note["text"]
    # Case 12. The note above is what remains possible.
    assert server.refused("rkb_write", **write("n-2", dict(note, kind="claim"))) == (
        "missing basis, check outcome or passage locator")
    # Case 10
    twin = {"title": "Another title", "DOI": "doi:10.5555/Synthetic.A"}
    assert server.refused("rkb_cite", request_id="n-3", entry=twin).startswith("DUPLICATE DOI: " + uids["seed-1"])
    # Case 28: the named work is another one, and only reading it shows that.
    clash = {"title": "Unrelated", "DOI": "10.5555/synthetic.c", "citation-key": "zeta2021drift"}
    said = server.refused("rkb_cite", request_id="n-7", entry=clash)
    assert said.startswith("DUPLICATE citation key: " + uids["seed-1"])
    assert server("rkb_bib", project="demo", find=uids["seed-1"])[0]["csl"]["DOI"] != clash["DOI"]
    # Case 11
    longer = record("note", "Claim audit: longer", f"RKB claim audit v1\nClaim: {CLAIM[:-1]}, but not at 40 C.")
    longer = server("rkb_write", **write("n-4", longer))[0]["uid"]
    found = [x["uid"] for x in pages(server, "rkb_search", project="demo", phrase="Claim: " + CLAIM)]
    assert set(found) == {longer, uids["ca-demo-3"]}
    assert [u for u in found if server("rkb_show", uid=u)[0]["text"].splitlines()[1] == "Claim: " + CLAIM] == [uids["ca-demo-3"]]
    assert count() == before + 1

    # Case 25: the same line in a note without the marker, and in a check of another claim.
    text = f"RKB claim audit v1\nClaim: {CLAIM}\nVerdict: supported."
    server("rkb_write", **write("d-1", record("note", "Reading list", "To do\nClaim: " + CLAIM)))
    rival = server("rkb_write", **write("d-2", record("claim", "Other claim", "Q7 is cheap.", [("basis", uids["seed-2"], 1)])))[0]["uid"]
    decoy = server("rkb_write", **write("d-3", record("check", "Other", text, [("checks", rival, 1)],
                                                      body={"outcome": "pass"})))[0]["uid"]
    assert audits(server, CLAIM, uids["seed-3"]) == [uids["ca-demo-3"]] and audits(server, CLAIM, rival) == [decoy]
    assert audits(server, CLAIM) == []

    # Case 26: the note of case 12, once a claim record exists.
    words, old_note = "Q7 stops all drift.", first[0]["uid"]
    assert audits(server, words) == [old_note]
    target = server("rkb_write", **write("k-1", record("claim", "Q7 stops drift", words, [("basis", uids["seed-2"], 1)])))
    pins = [("checks", target[0]["uid"], 1), ("context", uids["ca-demo-2"], 1)]
    check = record("check", note["title"], note["text"], pins, body={"outcome": "fail"})
    assert server.refused("rkb_write", **write("k-2", dict(check, uid=old_note, expected=1))).startswith("CONFLICT")
    check = record("check", note["title"], note["text"], [*pins, ("context", old_note, 1)], body={"outcome": "fail"})
    made = server("rkb_write", **write("k-3", check))[0]["uid"]
    assert audits(server, words, target[0]["uid"]) == [made]
    assert server("rkb_show", uid=old_note)[0]["revision"] == 1

    # Search is literal, ignores body and sorts by title.
    server("rkb_write", **write("n-5", record("note", "A plain title", "zebra " * 9 + "word", body={"hidden": "quagga"})))
    server("rkb_write", **write("n-6", record("note", "Zebra zebra", "zebra")))
    assert server("rkb_search", project="demo", phrase="quagga") == server("rkb_search", project="demo", phrase="zeb") == []
    assert [x["title"] for x in server("rkb_search", project="demo", phrase="zebra")] == ["A plain title", "Zebra zebra"]

    # Case 7
    for i in range(53):
        server("rkb_write", **write(f"p-{i}", record("note", f"Comment {i}", "paged remark", [("context", uids["seed-1"], 1)])))
    links = pages(server, "rkb_links", uid=uids["seed-1"])
    assert len(links) == len({x["uid"] for x in links}) == 54
    assert len({x["uid"] for x in pages(server, "rkb_search", project="demo", phrase="paged remark")}) == 53

    # Case 8: a correction of the passage. The claim, the check and the audit's evidence all rest on the old revision.
    old = server("rkb_show", uid=uids["seed-2"])[0]
    new = record("passage", old["title"], "Correction: drift fell from 4.0 to 3.8 units per day.",
                 [("quotes", uids["seed-1"], 1)], body=old["body"], uid=old["uid"], expected=1)
    server("rkb_write", **write("r-1", new))
    link, = [x for x in server("rkb_links", uid=uids["seed-3"]) if x["relation"] == "basis"]
    assert (link["stale"], link["revision"], link["own_revision"]) == (1, 1, 1)
    assert server("rkb_show", uid=old["uid"])[0]["revision"] == 2
    assert json.loads(cli(STORE, "--project", "demo", "show", old["uid"], "1").stdout)[0]["text"] == old["text"]
    twice = [x for x in pages(server, "rkb_links", uid=uids["seed-1"]) if x["uid"] == old["uid"]]
    assert [(x["revision"], x["stale"]) for x in twice] == [(1, 1), (2, 0)]
    # Case 9
    before = count()
    assert server.refused("rkb_write", **write("r-2", new)).startswith("CONFLICT")
    late = record("note", "Late", "late", [("context", old["uid"], 1)])
    assert server.refused("rkb_write", **write("r-3", late)) == "invalid or stale pin"
    assert count() == before
    # Case 27: A now disagrees as well. The revision replaces everything, and all its parts agree.
    audit = server("rkb_show", uid=audits(server, CLAIM, uids["seed-3"])[0])[0]
    evidence = [{"uid": old["uid"], "revision": 2, "class": "refutes", "level": "passage"},
                {"uid": uids["ca-demo-2"], "revision": 1, "class": "refutes", "level": "abstract"}]
    text = "\n".join((
        "RKB claim audit v1", "Claim: " + CLAIM, "Verdict: refuted. Confidence: moderate.",
        "Evidence: A, corrected, ratio 0.95; B, ratio 0.97.",
        "Strongest contrary evidence: none left. The first version of A, ratio 0.53, was corrected.",
        "Limitations: B read as abstract only; retractions not checked.",
        "Falsifier: a blinded comparison at 20 C with a ratio of 0.4 to 0.6."))
    again = record("check", audit["title"], text, [("checks", uids["seed-3"], 1)]
                   + [("context", e["uid"], e["revision"]) for e in evidence],
                   body=dict(audit["body"], verdict="refuted", outcome="fail", evidence=evidence),
                   uid=audit["uid"], expected=audit["revision"])
    assert server("rkb_write", **write("r-4", again)) == [{"uid": audit["uid"], "revision": 2}]
    assert count() == before
    back = server("rkb_show", uid=audit["uid"])[0]
    body = back["body"]
    assert back["text"] == text and f"Verdict: {body['verdict']}. Confidence: {body['confidence']}." in text
    assert body["outcome"] == {"supported": "pass", "refuted": "fail"}.get(body["verdict"], "cannot_assess")
    out = [x for x in pages(server, "rkb_links", uid=audit["uid"]) if x["direction"] == "out"]
    assert not any(x["stale"] for x in out) and {(x["uid"], x["revision"]) for x in out if x["relation"] == "context"} == {
        (e["uid"], e["revision"]) for e in body["evidence"]}
    assert audits(server, CLAIM, uids["seed-3"]) == [audit["uid"]]
    server.close()


def graph():
    """Cases 33 to 38, in a project of their own."""
    seed = json.dumps(dict(project="graph", **record("work", "Invented work", "An invented work.")))
    work = json.loads(cli(STORE, "write", "graph-1", data=seed).stdout)[0]["uid"]
    server = Server("--project", "graph", "--allow-write", home=STORE)
    ids = iter(range(1000))
    add = lambda *args, **more: server("rkb_write", request_id=f"g-{next(ids)}", record=record(*args, **more))[0]["uid"]
    passage = add("passage", "Main", "It halves.", [("quotes", work, 1)], body={"locator": "p. 1"})
    claim = add("claim", "Halves", "It halves.", [("basis", passage, 1)])
    rival = add("passage", "Appendix", "Not at 40 C.", [("quotes", work, 1)], body={"locator": "p. 9"})
    # Case 33
    assert trace(server, claim) == ({claim, passage, work, rival}, False)
    assert rival not in trace(server, claim, skip=lambda uid, x: (x["direction"], x["relation"]) == ("in", "quotes"))[0]
    # Case 34
    for target in (claim, passage, work):
        check = add("check", "Judged", "Judged.", [("checks", target, 1)], body={"outcome": "cannot_assess"})
        assert target in trace(server, check)[0]
        assert trace(server, check, skip=lambda uid, x: x["direction"] == "out") == ({check}, False)
    # Case 35: a chain of four steps, and then more than 100 records around one work.
    chain = [claim]
    for i in range(4):
        chain.append(add("claim", f"Step {i}", f"Step {i}.", [("basis", chain[-1], 1)]))
    reads = []

    def spy(tool, **arguments):
        if tool == "rkb_show":
            reads.append(arguments["uid"])
        return server(tool, **arguments)

    assert trace(spy, chain[-1]) == (set(chain[1:]), True) and reads == chain[:0:-1]
    reads.clear()
    for i in range(100):
        add("note", f"Remark {i}", "remark", [("context", work, 1)])
    seen, cut = trace(spy, work)
    assert cut and len(reads) == len(set(reads)) == 100 and set(reads) == seen

    # Case 36: a note that dropped its link, and one whose target has changed.
    dropped = add("note", "Dropped", "once linked", [("context", rival, 1)])
    kept = add("note", "Kept", "still linked", [("context", rival, 1)])
    add("note", "Dropped", "no longer linked", uid=dropped, expected=1)
    rows = lambda: {(x["uid"], x["revision"], x["own_revision"], x["stale"])
                    for x in pages(server, "rkb_links", uid=rival) if x["direction"] == "in"}
    assert rows() == {(dropped, 1, 1, 1), (kept, 1, 1, 0)}
    assert server("rkb_show", uid=dropped)[0]["revision"] == 2 and server("rkb_links", uid=dropped) == []
    add("passage", "Appendix", "Not at 45 C.", [("quotes", work, 1)], body={"locator": "p. 9"}, uid=rival, expected=1)
    assert rows() == {(dropped, 1, 1, 1), (kept, 1, 1, 1)}
    assert [(x["uid"], x["stale"]) for x in server("rkb_links", uid=kept)] == [(rival, 1)]

    # Case 37: the prefix counts, and two long claims differ only after the part that can be searched.
    assert server("rkb_search", project="graph", phrase="Claim: " + "a" * 493) == []
    assert "error" in server.ask("tools/call", {"name": "rkb_search", "arguments": {
        "project": "graph", "phrase": "Claim: " + "a" * 494}})
    long = "It halves " + "very " * 110 + "much"
    first, second = (add("note", "Claim audit", f"RKB claim audit v1\nClaim: {long}{end}") for end in (".", ", but rarely."))
    assert audits(server, long + ".", project="graph") == [first]
    assert audits(server, long + ", but rarely.", project="graph") == [second]
    assert audits(server, long, project="graph") == []

    # Case 38
    export = lambda offset: json.loads(server.raw("rkb_export", project="graph", format="bibtex", limit=1, offset=offset)[1][1])
    full, end = export(0), export(1)
    assert full["entries"] + len(full["skipped"]) == 1 and full["state"] and full["next_offset"] == 1
    assert (end["entries"], end["skipped"], end["state"], end["next_offset"]) == (0, {}, None, None)
    server.close()


def command():
    """The guide's shell lines, for a library without Git, a mapping or a server."""
    record_file = WORK / "record.json"
    record_file.write_text(json.dumps(record("note", "By command", "stored by command")))
    env = {"PATH": f"{BIN}:{os.environ['PATH']}", "STORE": str(STORE)}
    read, write = re.findall(r"```sh\n(.*?)```", DOCS["guide.md"], re.S)
    run = lambda line: subprocess.run(["sh", "-c", line], cwd=WORK, env=env, capture_output=True, text=True, timeout=10)
    assert len(json.loads(run(read).stdout)) > 1
    assert run(write).stdout == run(write).stdout != ""
    record_file.write_text(record_file.read_text() + " ")  # surrounding white space does not count
    assert run(write).returncode == 0
    record_file.write_text(record_file.read_text().replace(": ", ":  ", 1))
    assert run(write).stderr == "rkb: request id reused with different data\n"
    wrong = run(read.replace("--project demo", "--project none"))
    assert wrong.returncode == 1 and wrong.stderr.startswith("rkb:")
    # Case 42. Without the check, flock would leave a file there.
    env["STORE"] = str(WORK / "absent")
    for line in (read, write):
        nothing = run(line)
        assert (nothing.returncode, nothing.stdout, nothing.stderr) == (1, "", "")
        assert not (WORK / "absent").exists()
    env["STORE"] = str(STORE)
    # A wrapper that takes the lock itself works alone. With a second lock it looks like a running queue.
    wrapper = BIN / "library"
    wrapper.write_text('#!/bin/sh\nexec flock -n "$STORE" rkb --store "$STORE" "$@"\n')
    wrapper.chmod(0o700)
    alone = 'test -d "$STORE" && library --project demo projects'
    assert json.loads(run(alone).stdout)[0]["project"] == "demo"
    twice = run(alone.replace("library", 'flock -n "$STORE" library'))
    assert (twice.returncode, twice.stdout, twice.stderr) == (1, "", "")
    return lambda: (run(read), run(alone))


def queued(read):
    run = WORK / "run"
    queue = subprocess.Popen([str(BIN / "rkb-queue"), "--store", str(STORE), "--socket-dir", str(run), "--peer-uid",
                              str(os.getuid()), "--write", "demo"], text=True, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def until(text, command=None):
        if command:
            queue.stdin.write(command + "\n")
            queue.stdin.flush()
        for line in queue.stdout:
            if text in line:
                return
        raise AssertionError(text)

    try:
        until("every project is held")
        args = ("--socket", str(run / "queue.sock"), "--project", "demo", "--allow-write")
        held = Server(*args)
        assert held.p.wait(10) == 1  # no server at all while the project is held
        held.p.stdin.close()
        held.p.stdout.close()
        for busy in read():  # case 13
            assert (busy.returncode, busy.stdout, busy.stderr) == (1, "", "")
        until("open demo", "open demo")
        server = Server(*args)
        assert "rkb_write" in server.tools()  # it has started
        note = dict(request_id="q-1", record=record("note", "Queued", "queued remark"))
        until("drained demo", "hold demo")
        # Case 4
        assert server.refused("rkb_search", project="demo", phrase="queued remark") == "Local query failed."
        assert "outcome is unknown" in server.refused("rkb_write", **note)
        until("open demo", "open demo")
        # Case 5
        assert server("rkb_search", project="demo", phrase="queued remark") == []
        first = server("rkb_write", **note)
        assert server("rkb_write", **note) == first
        assert [x["uid"] for x in server("rkb_search", project="demo", phrase="queued remark")] == [first[0]["uid"]]
        server.close()
        until("stopped", "stop")
        assert queue.wait(10) == 0
    finally:
        queue.kill()
        queue.wait()
        queue.stdin.close()
        queue.stdout.close()
    assert [p.returncode for p in read()] == [0, 0]


with tempfile.TemporaryDirectory() as tmp:
    WORK = Path(tmp)
    BIN, STORE = WORK / "bin", WORK / "store"
    BIN.mkdir()
    for source in (sys.argv[1], sys.argv[2], REPO / "tools" / "rkb-mcp"):
        shutil.copy(source, BIN)
    (BIN / "rkb-mcp").chmod(0o700)
    assert cli(STORE, "init").returncode == 0
    # A project exists once it has a record, so the walkthrough's first call has one to go into.
    seed = json.dumps(dict(project="demo", **record("question", "Coating", "Is the coating useful?")))
    assert cli(STORE, "write", "start", data=seed).returncode == 0
    print("ok:", documents())
    ids = walkthrough()
    print("ok: walkthrough")
    scope(ids)
    storing(ids)
    graph()
    queued(command())
    assert json.loads(cli(STORE, "doctor").stdout)[0]["integrity"] == "ok"
    print("ok: checked acceptance cases 1 to 13, 23 to 28, 33 to 38, 41 and 42")
