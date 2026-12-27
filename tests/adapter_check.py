"""Run with python3 -I -B tests/adapter_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue.

Runs tools/rkb-mcp over standard input and output, with --socket, against the real service and against false ones.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

PATIENCE = 40
FAILED = "Local query failed."
UNKNOWN = "Local write failed or its outcome is unknown. Retry with the same request_id and record."
CONFLICT = "CONFLICT: stale revision, imported record or unknown id"
UNAVAILABLE = "rkb-mcp: project scope unavailable\n"
USAGE = "rkb-mcp: expected --socket PATH --project SLUG [--allow-write], with an absolute PATH\n"
rkb, queue = (str(Path(p).resolve()) for p in sys.argv[1:3])
tool = Path(__file__).resolve().parent.parent / "tools" / "rkb-mcp"


def note(title, **more):
    return dict(kind="note", title=title, text="Synthetic", **more)


def cli(*args, data=None):
    p = subprocess.run([rkb, "--store", str(store), *args], input=data, capture_output=True, timeout=PATIENCE)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def line(stream):
    assert select.select([stream], [], [], PATIENCE)[0], "no answer"
    return stream.readline()


class Service:
    def __init__(self):
        self.process = subprocess.Popen(
            [queue, "--store", str(store), "--socket-dir", str(run), "--peer-uid", str(os.getuid()),
             "--write", "demo", "--write", "other", "--read", "shelf"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert line(self.process.stdout) == b"ready, every project is held\n"

    def tell(self, command, answer=None):
        self.process.stdin.write(command.encode() + b"\n")
        self.process.stdin.flush()
        assert line(self.process.stdout).decode() == (answer or command) + "\n"

    def open(self):
        for slug in ("demo", "other", "shelf"):
            self.tell("open " + slug)

    def hold(self, slug):
        # An earlier reply may have reached its client just before the service counted it as sent.
        for _ in range(PATIENCE * 100):
            self.process.stdin.write(f"hold {slug}\n".encode())
            self.process.stdin.flush()
            if line(self.process.stdout).decode() == f"drained {slug}\n":
                return
            time.sleep(0.01)
        raise AssertionError("never drained")


class Adapter:
    """One rkb-mcp process. The one beside the trap must never use a store or the command."""

    def __init__(self, *args, folder="trap", env=None, start=None):
        self.process = subprocess.Popen(
            start or [sys.executable, "-I", "-S", "-B", str(Path(tmp) / folder / "rkb-mcp"), *args], cwd="/",
            env=ENV if env is None else env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.last = 0
        adapters.append(self)

    def send(self, data):
        self.process.stdin.write(data + b"\n")
        self.process.stdin.flush()
        return json.loads(line(self.process.stdout))

    def ask(self, method, params):
        self.last += 1
        reply = self.send(json.dumps(dict(jsonrpc="2.0", id=self.last, method=method, params=params)).encode())
        assert reply["id"] == self.last
        return reply.get("result", reply.get("error"))

    def call(self, name, **arguments):
        """The text of a result, or the code of a protocol error."""
        reply = self.ask("tools/call", dict(name="rkb_" + name, arguments=arguments))
        if "code" in reply:
            return reply["code"]
        text = reply["content"][0]["text"]
        assert (reply.get("isError") is True) == (not text.startswith("[")), reply
        return text

    def put(self, request, record):
        text = self.call("write", request_id=request, record=record)
        return json.loads(text)[0] if type(text) is str and text.startswith("[") else text

    def close(self):
        self.process.stdin.close()
        assert self.process.wait(PATIENCE) == 0
        assert self.process.stdout.read() == b"" and self.process.stderr.read() == b""


def reader(slug="demo", path=None):
    return Adapter("--socket", path or endpoint, "--project", slug)


def writer(slug="demo", path=None):
    return Adapter("--socket", path or endpoint, "--project", slug, "--allow-write")


def ready(adapter):
    """Wait until it has started, so that its own first questions are over before anything changes."""
    assert adapter.ask("ping", {}) == {}
    return adapter


def stops(adapter, message=UNAVAILABLE):
    """It must end by itself, before it answers anything."""
    out, err = adapter.process.communicate(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n', PATIENCE)
    assert (adapter.process.returncode, out, err.decode()) == (1, b"", message), err
    adapters.remove(adapter)


def framed(text, status=b"rows"):
    return b"%s\t%d\n%s" % (status, len(text), text)


class Fake:
    """A false service. It answers honestly for one empty project until it is told what to say instead."""

    def __init__(self, name):
        folder = Path(tmp) / name
        folder.mkdir(0o700)
        self.path = str(folder / "queue.sock")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen()
        self.seen = 0
        # What to send after the header and after the request, and then: close, wait or drip.
        self.script = None
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            client, _ = self.listener.accept()
            self.seen += 1
            threading.Thread(target=self.answer, args=(client,), daemon=True).start()

    def answer(self, client):
        with client, client.makefile("rb") as stream:
            try:
                self.speak(client, stream)
            except OSError:
                pass  # the adapter left

    def speak(self, client, stream):
        fields = stream.readline().split(b"\t")
        row = {"project": "demo", "title": "demo"}
        if fields[1] == b"write":
            row["access"] = "write"
        honest = b"go\n", framed(json.dumps([row]).encode() + b"\n"), "close"
        first, second, end = self.script or honest
        client.sendall(first)
        if first == b"go\n":
            stream.read(int(fields[-1]))
            client.sendall(second)
        while end == "drip":
            client.sendall(b" ")
            time.sleep(0.2)
        if end == "wait":
            stream.read(1)


with tempfile.TemporaryDirectory() as tmp:
    store, run, trap = Path(tmp) / "store", Path(tmp) / "run", Path(tmp) / "trap"
    endpoint, marker = str(run / "queue.sock"), Path(tmp) / "used"
    adapters = []
    # Everything that a fallback would need is there, but the command beside the adapter only leaves a mark.
    ENV = {"PATH": os.defpath, "HOME": str(Path(tmp) / "absent"), "RKB_HOME": str(store)}
    for folder in (trap, Path(tmp) / "direct"):
        folder.mkdir()
        shutil.copyfile(tool, folder / "rkb-mcp")
    shutil.copy(rkb, Path(tmp) / "direct" / "rkb")
    (trap / "rkb").write_text(f"#!/bin/sh\necho used >> '{marker}'\nexit 1\n")
    (trap / "rkb").chmod(0o700)
    stops(Adapter("--project", "demo"))
    assert marker.exists(), "the trap does not work"
    marker.unlink()

    cli("init")
    seeds = {slug: cli("write", "seed-" + slug, data=json.dumps(note("seed", project=slug)).encode())[0]
             for slug in ("demo", "other", "shelf", "closed")}

    # Nothing is served without a running service that has the project open.
    stops(reader())
    service = Service()
    stops(reader())
    stops(writer())
    service.open()
    for slug in ("closed", "none", "", "demo ", "demo\t8", "demo\n", "' OR 1=1 --", "x" * 2000):
        stops(reader(slug))
        stops(writer(slug))
    stops(writer("shelf"))
    socket_args = ("--socket", endpoint)
    for args in (["--socket"], socket_args, [*socket_args, "--project"], [*socket_args, "--allow-write"],
                 [*socket_args, "--allow-write", "--project", "demo"], [*socket_args, "--project", "demo", "x"],
                 [*socket_args, "--project", "demo", "--allow-write", "--allow-write"], [*socket_args, *socket_args],
                 ["--socket", "run/queue.sock", "--project", "demo"], ["--socket", "", "--project", "demo"]):
        stops(Adapter(*args), USAGE)
    stops(Adapter("--project", "demo", *socket_args),
          "rkb-mcp: expected no arguments or --project SLUG [--allow-write]\n")
    # Only a real socket in a real, private directory is used.
    odd = Path(tmp) / "odd"
    odd.mkdir(0o700)
    (odd / "file").write_text("")
    (odd / "link").symlink_to(endpoint)
    (Path(tmp) / "linked").symlink_to(run)
    for path in (odd / "absent", odd / "file", odd / "link", odd, Path(tmp) / "linked" / "queue.sock",
                 endpoint + "/", odd / ("x" * 120)):
        stops(reader(path=str(path)))
    run.chmod(0o750)
    stops(reader())
    run.chmod(0o700)
    # So is only a process of this user. The kernel's answer is replaced here, once by the truth.
    for other, works in ((0, True), (1, False)):
        code = ("import os,runpy,socket,struct,sys; sys.argv=sys.argv[1:]; socket.socket.getsockopt=lambda *_:"
                f"struct.pack('=iII',1,os.geteuid()+{other},0); runpy.run_path(sys.argv[0],run_name='__main__')")
        adapter = Adapter(start=[sys.executable, "-I", "-S", "-B", "-c", code, str(trap / "rkb-mcp"), *socket_args,
                                 "--project", "demo"])
        if works:
            assert adapter.ask("ping", {}) == {}
        else:
            stops(adapter)
    print("PASS socket start: held, missing, foreign or unsafe endpoints and wrong arguments serve nothing")

    # Four records that rest on each other.
    author = ready(writer())
    texts = dict(title="Chain \u6e2c\u5b9a", text="chained sentence \U0001f9ea")
    source = author.put("chain-1", dict(kind="work", body={"mass": "1.2300"}, **texts))
    located = author.put("chain-2", dict(kind="passage", body={"locator": "p. 3"}, pins=[dict(source, rel="quotes")],
                                         **texts))
    stated = author.put("chain-3", dict(kind="claim", pins=[dict(located, rel="basis")], **texts))
    checked = author.put("chain-4", dict(kind="check", body={"outcome": "pass"}, pins=[dict(stated, rel="checks")],
                                         **texts))
    assert author.put("chain-5", dict(kind="work", uid=source["uid"], expected=1, **texts)) == dict(source, revision=2)
    foreign = writer("other").put("foreign", note("foreign"))

    # Both modes give the same answers, to the byte.
    asked = [("initialize", {"protocolVersion": "2025-06-18"}), ("ping", {}), ("tools/list", {}), ("other", {})]
    asked += [("tools/call", dict(name="rkb_" + name, arguments=arguments)) for name, arguments in (
        ("projects", {}), ("list", dict(project="demo")),
        ("list", dict(project="demo", kind="work", limit=1, offset=0)),
        ("list", dict(project="demo", kind="a\tb\nc")), ("list", dict(project="demo", offset=50)),
        ("search", dict(project="demo", phrase="chained sentence \U0001f9ea")),
        ("search", dict(project="demo", phrase="chained", kind="claim", limit=50)),
        ("search", dict(project="demo", phrase="a\tb\n\"c* OR")),
        ("search", dict(project="demo", phrase="\U0001f9ea" * 500)),
        *((name, dict(uid=x["uid"])) for name in ("show", "links")
          for x in (source, located, stated, checked, foreign, seeds["shelf"], dict(uid="0" * 32))),
        ("links", dict(uid=located["uid"], limit=1, offset=1)),
        ("search", dict(project="other", phrase="foreign")), ("list", dict(project="shelf")), ("show", dict(uid="x")),
        ("show", dict(uid=source["uid"], revision=1)), ("list", dict(project="demo", limit=51)), ("stats", {}),
        ("doctor", {}), ("write", {}))]
    for extra, scope in (((), {"version": 1, "project": "demo"}),
                         (("--allow-write",), {"version": 2, "project": "demo", "access": "write"})):
        direct = Adapter("--project", "demo", *extra, folder="direct")
        through = Adapter(*socket_args, "--project", "demo", *extra, env={"PATH": os.defpath})
        replies = [through.ask(*x) for x in asked]
        assert replies == [direct.ask(*x) for x in asked]
        assert replies[0]["capabilities"] == {"tools": {}, "experimental": {"rkb/project-scope": scope}}
        assert len(replies[2]["tools"]) == (13 if extra else 8)
        found = [r["content"][0]["text"] for r in replies if "content" in r and not r.get("isError")]
        # Nothing tells of a record elsewhere.
        assert len(found) == 24 and not any(foreign["uid"] in x or seeds["shelf"]["uid"] in x for x in found)
        assert json.loads(found[0]) == [{"project": "demo", "title": "demo"}]
        shown = json.loads(found[9])[0]
        assert (shown["uid"], shown["revision"]) == (source["uid"], 2)
    shelf = reader("shelf")
    assert json.loads(shelf.call("show", uid=seeds["shelf"]["uid"]))[0]["title"] == "seed"
    assert shelf.call("show", uid=source["uid"]) == "[]\n"
    assert shelf.call("write", request_id="x", record=note("x")) == -32602
    # A line that is too long is dropped, also without writes.
    assert shelf.send(b" " * 9_000_000)["error"]["code"] == -32602
    assert shelf.ask("ping", {}) == {}
    print("PASS socket reads: all five tools answer as in direct mode, within one project")

    # The same request gives the same receipt in every mode, whatever the order of its fields.
    plain = note("plain", body={"b": 1, "a": "\u00e9"})
    first = author.put("plain", plain)
    assert first["revision"] == 1
    assert author.put("plain", dict(reversed(plain.items()))) == first
    assert Adapter("--project", "demo", "--allow-write", folder="direct").put("plain", plain) == first
    stable = json.dumps(plain, ensure_ascii=False, sort_keys=True).encode()
    assert cli("--project", "demo", "--allow-write", "write", "plain", data=stable) == [first]
    assert author.put("chain-1", dict(kind="work", body={"mass": "1.2300"}, **texts)) == source
    before = cli("stats"), cli("doctor")
    stranger = ready(writer("other"))
    assert author.put("plain", note("changed")) == "request id reused with different data"
    for uid in (foreign["uid"], seeds["shelf"]["uid"], "0" * 32):
        assert author.put("absent", note("x", uid=uid, expected=1)) == CONFLICT
        pins = [dict(rel="context", uid=uid, revision=1)]
        assert author.put("absent", note("x", pins=pins)) == "invalid or stale pin"
    assert author.put("stale", note("x", uid=source["uid"], expected=1)) == CONFLICT
    assert author.put("stale", note("x", pins=[dict(source, rel="context")])) == "invalid or stale pin"
    assert author.put("bad", dict(note("x"), kind="claim")) == "missing basis, check outcome or passage locator"
    for request, record in (("a\tb", plain), ("", plain), ("x", dict(plain, project="other")),
                            ("x", dict(plain, text="x" * 1_048_577))):
        assert author.put(request, record) == -32602
    assert (cli("stats"), cli("doctor")) == before
    assert stranger.put("plain", plain) != first
    # The longest record that can be sent comes back whole.
    room = 1_048_576 - len(json.dumps(dict(kind="note", title="long", text=""), sort_keys=True))
    long = author.put("long", dict(kind="note", title="long", text="y" * room))
    assert json.loads(author.call("show", uid=long["uid"]))[0]["text"] == "y" * room

    team = [ready(writer()) for _ in range(4)]
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        same = list(pool.map(lambda a: a.put("same", note("same")), team))
        assert same[0]["revision"] == 1 and same == [same[0]] * 4, same
        edit = note("edited", uid=first["uid"], expected=1)
        ends = list(pool.map(lambda i: team[i].put(f"edit-{i}", edit), range(4)))
        assert sorted(map(str, ends)) == sorted([str(dict(first, revision=2)), *[CONFLICT] * 3]), ends

        def work(i):
            for n in range(10):
                done = team[i].put(f"team-{i}-{n}", note(f"team {i} {n}"))
                assert json.loads(team[i].call("show", uid=done["uid"]))[0]["title"] == f"team {i} {n}"

        list(pool.map(work, range(4)))
    print("PASS socket writes: receipts, retries, conflicts, foreign records, size and concurrent adapters")

    # A hold and a restart end every call safely. The same adapters go on once the project is open again.
    viewer = ready(reader())

    def fails():
        assert viewer.call("projects") == viewer.call("show", uid=source["uid"]) == FAILED
        assert author.call("list", project="demo") == FAILED
        assert author.put("plain", plain) == author.put("later", note("later")) == UNKNOWN

    def works():
        assert json.loads(viewer.call("show", uid=source["uid"]))[0]["uid"] == source["uid"]
        assert author.put("plain", plain) == first

    service.hold("demo")
    fails()
    stops(reader())
    assert stranger.put("plain", plain)["revision"] == 1
    service.tell("open demo")
    works()
    service.tell("stop", "stopped")
    assert service.process.wait(PATIENCE) == 0 and not run.exists()
    fails()
    service = Service()
    fails()
    service.open()
    works()
    service.process.kill()
    assert service.process.wait(PATIENCE) == -9 and run.exists()
    fails()
    shutil.rmtree(run)
    service = Service()
    fails()
    service.open()
    works()
    assert [r["title"] for r in cli("list", "demo", "-", "200")].count("later") == 0
    assert author.put("later", note("later"))["revision"] == 1
    print("PASS socket lifecycle: hold, stop, restart, kill and reconnection without a fallback")

    # False services. Whatever they say, the client learns nothing from it and nothing is sent twice.
    fake = Fake("fake")
    row = '{"project":"demo","title":"demo"}'
    # Not a project's rows, though they may be JSON.
    bad_rows = ["{}", "[1]", "null", '["SECRET"]', "[[]]", f"[{row},{row}]", f"[{row}", f"[{row}]x", "[NaN]",
                *(f"[{x}]" for x in (row.replace(':"demo"', ':"other"', 1), '{"project":"demo"}',
                                     row.replace("title", "other"), row.replace("}", ',"more":"SECRET"}'),
                                     row.replace("}", ',"title":"SECRET"}'), row.replace(':"demo"}', ":1}"),
                                     row.replace(':"demo"}', ":NaN}"),
                                     row.replace(':"demo"}', ":" + "1" * 32 + "}")))]
    for text in ("[]", *bad_rows):
        fake.script = b"go\n", framed(text.encode()), "close"
        stops(reader(path=fake.path))
    # A writer needs to be told that it may write, by a service that was ready for the question.
    fake.script = b"go\n", framed(f"[{row}]".encode()), "close"
    stops(writer(path=fake.path))
    for first_reply in (framed(f"[{row}]".encode()), b"refused\tunsupported protocol version\n"):
        fake.script = first_reply, b"", "close"
        stops(reader(path=fake.path))
    fake.script = None
    misled = ready(writer(path=fake.path))

    receipt = json.dumps({"uid": "5e" * 16, "revision": 1})

    def says(first, second, expected_read, expected_write):
        fake.script = first, second, "close"
        seen = fake.seen
        assert misled.call("projects") == expected_read, (first[:80], second[:80])
        assert misled.put("x", plain) == expected_write, (first[:80], second[:80])
        assert fake.seen == seen + 2

    for first_reply in (b"", b"go", b"\n", b"SECRET\n", b"\xff\n", b"go\n[]\n", b"go \n", b"x" * 70_000,
                        b"not_run\tSECRET\n", b"refused\tSECRET\n", b"rows\t3\n[]", b"unknown\tSECRET\n",
                        framed(f"[{row}]\n".encode()), b"committed\t" + receipt.encode() + b"\n",
                        b"replayed\t" + receipt.encode() + b"\n"):
        says(first_reply, b"", FAILED, UNKNOWN)
    for second_reply in (b"", b"\n", b"rows\t3", b"rows\t4\n[]\n", b"rows\t2\n[]\n", b"rows\t03\n[]\n",
                         b"rows\t-3\n[]\n", b"rows\n[]\n", framed(b"[}\n"), framed(b"[\xff]\n"),
                         framed(b"[" * 100_000), framed(b"[]\n", b"SECRET"), b"rows\t%d\n[" % 2**40,
                         framed(b"[" + b" " * 2_097_151 + b"]"), framed(b"[" + b" " * 3_000_000 + b"]"),
                         b"rows\t" + b"0" * 1030 + b"3\n[]\n", *(framed(x.encode()) for x in bad_rows),
                         b"not_run\tSECRET\n", b"refused\tSECRET\n", b"unknown\tSECRET\n", b"go\n",
                         b"committed\t" + receipt.encode(), b"committed\t" + receipt.encode() + b"\nmore",
                         b"committed\n", b"committed\tSECRET\n",
                         *(b"committed\t" + x.encode() + b"\n" for x in (
                             "{}", "[]", "1", '["uid","revision"]', '{"uid":"SECRET"}', '{"uid":1,"revision":1}',
                             receipt.replace("5e", "SECRET", 1), receipt.replace("5e", "5E"),
                             receipt.replace('"' + "5e" * 16 + '"', "1" * 32),
                             *(receipt.replace(": 1}", f": {x}}}") for x in (
                                 "0", "-1", "2", "1" * 32, "true", '"1"', "1.0", "NaN", '1, "revision": 1', '1, "more": 1')))),
                         b"refused\tinvalid record\nmore",
                         b"not_run\tinvalid record\n", b"unknown\tinvalid record\n"):
        says(b"go\n", second_reply, FAILED, UNKNOWN)
    # What is well formed does get through.
    says(b"refused\tinvalid record\n", b"", FAILED, "invalid record")
    says(b"go\n", b"refused\tinvalid record\n", FAILED, "invalid record")
    says(b"go\n", framed(b"[]\n"), "[]\n", UNKNOWN)
    for status in (b"committed", b"replayed"):
        says(b"go\n", status + b"\t" + receipt.encode() + b"\n", FAILED, json.loads(receipt))
    # The longest result there can be.
    says(b"go\n", framed(b"[" + b" " * 2_097_150 + b"]"), "[" + " " * 2_097_150 + "]", UNKNOWN)
    # A revision has the UID and the revision that follow from its request.
    top = 2**31 - 1
    for uid, revision, good in (("ab" * 16, 2**31, True), ("ab" * 16, top, False), ("5e" * 16, 2**31, False)):
        answer = {"uid": uid, "revision": revision}
        fake.script = b"go\n", b"committed\t" + json.dumps(answer).encode() + b"\n", "close"
        assert misled.put("x", note("x", uid="ab" * 16, expected=top)) == (answer if good else UNKNOWN)
    # Other results are held to their request as well. What a record holds is passed on as it is.
    found = dict(uid="odd \"uid", revision=5_000_000_000, kind="k", origin="zotero", title="t")
    listed = dict(found, snippet="s")
    shown = dict(found, project="demo", uid="ab" * 16, text="t", body={}, created="c", document=None)
    link = dict(direction="in", relation="r", detail={}, uid="u", kind="k", title="t", revision=1, own_revision=1,
                stale=0)
    for name, arguments, good, bad in (
            ("list", dict(project="demo", limit=2), [listed] * 2,
             ([listed] * 3, [shown], [dict(listed, revision=0)], [dict(listed, snippet=None)], [listed, "SECRET"],
              [dict(listed, uid=10**31)], [dict(listed, revision=10**31)])),
            ("search", dict(project="demo", phrase="x", limit=1), [listed], ([listed] * 2, [link])),
            ("show", dict(uid="ab" * 16), [shown],
             ([shown] * 2, [dict(shown, project="other")], [dict(shown, uid="5e" * 16)], [dict(shown, body=[])],
              [dict(shown, document=1)], [dict(shown, document=10**31)], [dict(shown, title=10**31)],
              [dict(shown, body=10**31)], [dict(shown, revision=True)], [listed])),
            ("links", dict(uid="ab" * 16, limit=1), [link],
             ([link] * 2, [dict(link, own_revision=0)], [dict(link, stale="SECRET")], [shown]))):
        for value, text in ((good, None), ([], None), *((x, FAILED) for x in bad)):
            wire = json.dumps(value)
            fake.script = b"go\n", framed(wire.encode()), "close"
            assert misled.call(name, **arguments) == (text or wire), (name, wire)
    for body in ('{"a": 1, "a": 2}', '{"a": [1e999, ' + "9" * 5000 + "]}"):
        wire = json.dumps([shown]).replace('"body": {}', '"body": ' + body)
        fake.script = b"go\n", framed(wire.encode()), "close"
        assert misled.call("show", uid="ab" * 16) == wire
    fake.script = None
    assert json.loads(misled.call("projects"))[0]["project"] == "demo"

    # One deadline covers a whole call, whether the service says nothing, stops half way or never quite ends.
    slow = [("silent", b"", b"", "wait"), ("half", b"go\n", b"rows\t9\n[", "wait"),
            ("late", b"go\n", b"committed\t" + receipt.encode() + b"\n", "wait"), ("drip", b"go\n", b"rows\t", "drip")]

    def outlast(case):
        name, *script = case
        fake = Fake(name)
        both = [ready(writer(path=fake.path)) for _ in range(2)]
        fake.script = script
        start = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            read, write = pool.submit(both[0].call, "projects"), pool.submit(both[1].put, "x", plain)
            assert (read.result(), write.result()) == (FAILED, UNKNOWN), name
        assert 14 < time.monotonic() - start < 30, name

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        list(pool.map(outlast, slow))
    works()
    print("PASS socket failures: malformed, oversized, partial and late replies stay safe and are never retried")

    for adapter in adapters:
        adapter.close()
    service.tell("stop", "stopped")
    assert service.process.wait(PATIENCE) == 0 and not run.exists()
    assert not marker.exists(), "the command was used"
    assert cli("doctor")[0]["integrity"] == "ok"
