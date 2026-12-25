"""Run with python3 -I -B tests/rollout_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue.

Rehearses RUNBOOK.md with synthetic data: two domains, each with its own store and queue. Unlike the other tests, it
never opens a store while its queue runs.
"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

PATIENCE = 40
FAILED = "Local query failed."
UNKNOWN = "Local write failed or its outcome is unknown. Retry with the same request_id and record."
REUSED = "request id reused with different data"
TABLES = ("project", "imported", "record", "revision", "document", "attachment", "edge", "receipt")
PAPER = b"a synthetic paper"
rkb, queue = (str(Path(p).resolve()) for p in sys.argv[1:3])
tools = Path(__file__).resolve().parent.parent / "tools"


def note(title, **more):
    return dict(kind="note", title=title, text="Synthetic", **more)


@contextlib.contextmanager
def stopped(store):
    """The lock that `flock -n STORE` takes. Fails while a queue or other maintenance has the store."""
    fd = os.open(store, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def run(*args, data=None):
    p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=PATIENCE)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def cli(store, *args, data=None):
    with stopped(store):
        return run(rkb, "--store", str(store), *args, data=data)


def archive(mode, source, target):
    # A snapshot is not a store, but locking it does no harm.
    with stopped(source):
        run(sys.executable, "-I", "-S", "-B", str(tools / "rkb-archive"), mode, str(source), str(target))


def rows(store):
    """Every row of every table, in order."""
    with stopped(store):
        db = sqlite3.connect(store / "store.db")
        try:
            return {t: sorted(db.execute(f"select * from {t}"), key=repr) for t in TABLES}
        finally:
            db.close()


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def identity(store, folder):
    """What the runbook notes about a store, the socket directory of its queue and the socket."""
    found = [os.lstat(path) for path in (store, folder, folder / "queue.sock")]
    return [(s.st_dev, s.st_ino, s.st_uid, s.st_mode) for s in found]


def journal(store):
    """The journal mode in the header of the database: 2 for WAL, 1 for a rollback journal."""
    with open(store / "store.db", "rb") as f:
        return tuple(f.read(20)[18:])


def libraries(pid):
    """The SQLite files that a process has loaded."""
    return {line.split(maxsplit=5)[5].strip() for line in open(f"/proc/{pid}/maps") if "libsqlite3" in line}


def line(stream):
    assert select.select([stream], [], [], PATIENCE)[0], "no answer"
    return stream.readline()


class Domain:
    """One store and the queue that serves it."""

    def __init__(self, store, *grants):
        self.store, self.run = store, store.with_name(store.name + "-run")
        self.endpoint, self.grants = str(self.run / "queue.sock"), grants

    def command(self, sockets=None):
        return [queue, "--store", str(self.store), "--socket-dir", str(sockets or self.run), "--peer-uid",
                str(os.getuid()), *self.grants]

    def start(self):
        self.process = subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert line(self.process.stdout) == b"ready, every project is held\n"
        self.made = identity(self.store, self.run)

    def refuses(self, message, sockets=None):
        p = subprocess.run(self.command(sockets), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=PATIENCE)
        assert p.returncode == 1 and message in p.stderr and p.stdout == "", p

    def tell(self, command):
        self.process.stdin.write(command.encode() + b"\n")
        self.process.stdin.flush()
        return line(self.process.stdout).decode()[:-1]

    def open(self):
        for slug in self.grants[1::2]:
            assert self.tell("open " + slug) == "open " + slug

    def hold(self):
        for slug in self.grants[1::2]:
            for _ in range(PATIENCE * 100):
                if self.tell("hold " + slug) == "drained " + slug:
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("never drained")

    def stop(self):
        self.hold()
        assert self.tell("stop") == "stopped"
        self.ended()

    def ended(self):
        assert self.process.wait(PATIENCE) == 0 and not self.run.exists()

    def set_aside(self, stale):
        """Move the socket directory of a dead queue, with the store locked and only if it is the noted one."""
        with stopped(self.store):
            assert identity(self.store, self.run) == self.made and os.listdir(self.run) == ["queue.sock"]
            assert not os.path.lexists(stale)
            self.run.rename(stale)
            assert not os.path.lexists(self.run) and identity(self.store, stale) == self.made


class Agent:
    """One rkb-mcp process. The rkb beside it only leaves a mark, and RKB_HOME names the real store."""

    def __init__(self, domain, *extra, slug="demo", endpoint=None):
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(tmp / "trap" / "rkb-mcp"), "--socket", endpoint or domain.endpoint,
             "--project", slug, *extra], env={"PATH": os.defpath, "RKB_HOME": str(domain.store)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def ask(self, method, **params):
        data = dict(jsonrpc="2.0", id=1, method=method, params=params)
        self.process.stdin.write(json.dumps(data).encode() + b"\n")
        self.process.stdin.flush()
        reply = json.loads(line(self.process.stdout))
        return reply["result"] if "result" in reply else reply["error"]["code"]

    def call(self, name, **arguments):
        reply = self.ask("tools/call", name="rkb_" + name, arguments=arguments)
        if type(reply) is int:
            return reply
        text = reply["content"][0]["text"]
        return text if reply.get("isError") else json.loads(text)

    def put(self, request, record):
        reply = self.call("write", request_id=request, record=record)
        return reply[0] if type(reply) is list else reply

    def close(self):
        out, err = self.process.communicate(timeout=PATIENCE)
        assert (self.process.returncode, out, err) == (0, b"", b"")


def readiness(domain, *extra, slug="demo"):
    """The check in the runbook. Gives the confirmed scope, or None if the server served nothing."""
    agent = Agent(domain, *extra, slug=slug)
    out, err = agent.process.communicate(
        b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n', PATIENCE)
    if agent.process.returncode:
        assert (agent.process.returncode, out, err) == (1, b"", b"rkb-mcp: project scope unavailable\n"), err
        return None
    return json.loads(out)["result"]["capabilities"]["experimental"]["rkb/project-scope"]


class Relay:
    """Passes requests on to a queue, keeps every reply and, while `lose` is set, does not deliver the final one."""

    def __init__(self, domain):
        folder = tmp / "relay"
        folder.mkdir(0o700)
        self.path, self.target = str(folder / "queue.sock"), domain.endpoint
        self.lose, self.replies = False, []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            client, _ = self.listener.accept()
            # The files are closed too, because an open one would keep its connection open.
            with (client, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as service,
                  client.makefile("rb") as asked, service.makefile("rb") as answered):
                try:
                    service.connect(self.target)
                except OSError:
                    continue  # no service, so the client gets no reply either
                header = asked.readline()
                service.sendall(header)
                first = answered.readline()
                client.sendall(first)
                if first == b"go\n":
                    service.sendall(asked.read(int(header.split(b"\t")[-1])))
                    reply = answered.read()
                    self.replies.append(reply)
                    if not self.lose:
                        client.sendall(reply)


os.umask(0o077)
with tempfile.TemporaryDirectory() as name:
    tmp = Path(name).resolve()
    marker = tmp / "used"
    (tmp / "trap").mkdir()
    shutil.copyfile(tools / "rkb-mcp", tmp / "trap" / "rkb-mcp")
    (tmp / "trap" / "rkb").write_text(f"#!/bin/sh\necho used >> '{marker}'\nexit 1\n")
    (tmp / "trap" / "rkb").chmod(0o700)

    alpha = Domain(tmp / "alpha", "--write", "demo", "--read", "shelf")
    beta = Domain(tmp / "beta", "--write", "demo")
    for domain in (alpha, beta):
        run(rkb, "--store", str(domain.store), "init")
        for slug in domain.grants[1::2]:
            cli(domain.store, "write", "seed-" + slug, data=json.dumps(note("seed", project=slug)))
        assert journal(domain.store) == (2, 2)
    # RKB has no command that adds a document.
    digest = hashlib.sha256(PAPER).hexdigest()
    with stopped(alpha.store):
        db = sqlite3.connect(alpha.store / "store.db", isolation_level=None)
        db.execute("pragma foreign_keys=on")
        db.execute("begin")
        number = db.execute("""insert into record(project,kind,origin,external)
                               values('demo','work','zotero','Z')""").lastrowid
        db.execute("insert into revision(id,n,title,text,body) values(?,1,'Import','Synthetic import','{}')", (number,))
        db.execute("insert into document values(?,?)", (digest, len(PAPER)))
        db.execute("insert into attachment values(?,?)", (number, digest))
        db.execute("commit")
        db.close()
        (alpha.store / "documents").mkdir()
        (alpha.store / "documents" / digest).write_bytes(PAPER)

    # Both languages load one SQLite file, and it has FTS5.
    (ours,) = libraries("self")
    for binary in (rkb, queue):
        traced = subprocess.run([binary], env={"LD_TRACE_LOADED_OBJECTS": "1"}, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=PATIENCE)
        (found,) = re.findall(r"libsqlite3\S* => (\S+)", traced.stdout)
        assert os.path.samefile(found, ours), found
    db = sqlite3.connect(":memory:")
    db.execute("create virtual table t using fts5(x)")
    db.execute("insert into t values('synthetic')")
    assert db.execute("select count(*) from t where t match 'synthetic'").fetchone() == (1,)
    db.close()
    assert cli(alpha.store, "search", "demo", "Synthetic import")[0]["title"] == "Import"
    print("PASS SQLite runtime: Rust and Python load one library with FTS5, and stores use WAL")

    # Without a control input the queue ends at once.
    p = subprocess.run(alpha.command(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PATIENCE)
    assert (p.returncode, p.stdout, p.stderr) == (0, "ready, every project is held\nstopped\n", "")

    # The runbook's first example: one project, only for reading.
    plain = Domain(alpha.store, "--read", "demo")
    plain.start()
    assert readiness(plain) is None
    plain.open()
    assert readiness(plain) == {"version": 1, "project": "demo"} and readiness(plain, "--allow-write") is None
    plain.stop()

    # Held, then open. Reading is the default, and writing needs both approvals.
    for domain in (alpha, beta):
        domain.start()
        assert readiness(domain) is None and readiness(domain, "--allow-write") is None
        domain.open()
    (loaded,) = libraries(alpha.process.pid)
    assert os.path.samefile(loaded, ours)
    assert readiness(alpha) == {"version": 1, "project": "demo"}
    assert readiness(alpha, "--allow-write") == {"version": 2, "project": "demo", "access": "write"}
    assert readiness(alpha, slug="shelf") == {"version": 1, "project": "shelf"}
    assert readiness(alpha, "--allow-write", slug="shelf") is None
    viewer = Agent(alpha)
    assert viewer.put("viewer", note("x")) == -32602
    first, second, apart = Agent(alpha, "--allow-write"), Agent(alpha, "--allow-write"), Agent(beta, "--allow-write")
    agents = [viewer, first, second, apart]

    # Two clients build on each other's records. The other library knows nothing of them.
    source = first.put("work", dict(kind="work", title="Source", text="First draft"))
    quoted = second.put("passage", dict(kind="passage", title="Quoted", text="A sentence", body={"locator": "p. 1"},
                                        pins=[dict(source, rel="quotes")]))
    claim = first.put("claim", dict(kind="claim", title="Claimed", text="A finding", pins=[dict(quoted, rel="basis")]))
    revised = second.put("revise", dict(kind="work", title="Source", text="Second draft", uid=source["uid"],
                                        expected=1))
    assert revised == dict(source, revision=2)
    assert viewer.call("show", uid=source["uid"])[0]["text"] == "Second draft"
    links = first.call("links", uid=quoted["uid"])
    assert {link["relation"]: link["stale"] for link in links} == {"quotes": 1, "basis": 0}
    assert apart.call("show", uid=source["uid"]) == []

    def separate(request):
        """The other domain takes writes as if nothing had happened."""
        assert beta.process.poll() is None
        assert apart.put(request, note(request))["revision"] == 1

    def fails():
        assert viewer.call("show", uid=source["uid"]) == FAILED
        assert first.put("work", dict(kind="work", title="Source", text="First draft")) == UNKNOWN
        assert second.call("projects") == FAILED

    def works():
        assert viewer.call("show", uid=source["uid"])[0]["revision"] == 2
        assert first.put("work", dict(kind="work", title="Source", text="First draft")) == source
        assert second.call("projects") == [{"project": "demo", "title": "demo"}]

    # Neither a second queue nor maintenance gets in, and the running queue does not notice.
    alpha.refuses("another queue service", tmp / "second-run")
    assert not (tmp / "second-run").exists()
    try:
        with stopped(alpha.store):
            raise AssertionError("the lock is free")
    except BlockingIOError:
        pass
    works()
    print("PASS everyday use: held start, readiness, default reads, both write approvals and one service per store")

    alpha.hold()
    fails()
    separate("during-hold")
    alpha.open()
    works()
    alpha.stop()
    fails()
    separate("during-stop")
    # Maintenance keeps the queue out in turn.
    with stopped(alpha.store):
        alpha.refuses("another queue service")
        assert not alpha.run.exists()
    assert cli(alpha.store, "doctor")[0]["integrity"] == "ok"
    earlier = tmp / "earlier"
    archive("backup", alpha.store, earlier)
    before = rows(alpha.store)
    alpha.start()
    fails()
    alpha.open()
    works()
    # The end of the control input is a clean stop too.
    alpha.process.stdin.close()
    assert line(alpha.process.stdout) == b"stopped\n"
    alpha.ended()
    alpha.start()
    alpha.open()
    works()
    print("PASS hold, drain, stop, maintenance and held restart: agents reconnect, and the other library is unaffected")

    # The queue commits a write and answers, but the answer is lost. Then the queue is killed.
    relay = Relay(alpha)
    unlucky = Agent(alpha, "--allow-write", endpoint=relay.path)
    agents.append(unlucky)
    assert unlucky.ask("ping") == {}
    lost = note("lost", body={"b": 1, "a": "2.50"})
    relay.lose = True
    assert unlucky.put("lost-1", lost) == UNKNOWN
    status, detail = relay.replies[-1].decode().rstrip("\n").split("\t")
    receipt = json.loads(detail)
    assert status == "committed" and receipt["revision"] == 1
    relay.lose = False
    alpha.process.kill()
    assert alpha.process.wait(PATIENCE) == -9 and alpha.run.exists()
    fails()
    assert unlucky.put("lost-1", lost) == UNKNOWN
    separate("during-crash")
    # Recovery, in the order of the runbook. Taking the lock proves that the queue is gone.
    kept = tmp / "kept"
    with stopped(alpha.store):
        shutil.copytree(alpha.store, kept)
    alpha.refuses("socket directory exists")
    assert cli(alpha.store, "doctor")[0]["integrity"] == "ok"
    # The note does not fit the live directory of the other queue, nor does that queue's note fit this store.
    assert identity(alpha.store, beta.run) not in (alpha.made, beta.made)
    alpha.set_aside(tmp / "stale-run")
    alpha.start()
    fails()
    alpha.open()
    works()
    # The same request gives the same receipt, from any client. Another record under its ID is refused.
    assert unlucky.put("lost-1", lost) == receipt
    assert relay.replies[-1].decode() == f"replayed\t{detail}\n"
    assert second.put("lost-1", dict(reversed(lost.items()))) == receipt
    assert unlucky.put("lost-1", note("changed")) == REUSED
    alpha.stop()
    after = rows(alpha.store)
    added = {t: [r for r in after[t] if r not in before[t]] for t in TABLES}
    assert {t: len(r) for t, r in added.items() if r} == {"record": 1, "revision": 1, "receipt": 1}, added
    assert all(r in after[t] for t in TABLES for r in before[t])
    # The copy made before anything else opened the store already had that write.
    assert rows(kept) == after
    print("PASS lost reply, kill and recovery: one durable write, the same receipt, and conflicting reuse refused")

    # A current backup, restored elsewhere, is a complete and independent store.
    current, restored = tmp / "current", Domain(tmp / "restored", *alpha.grants)
    archive("backup", alpha.store, current)
    assert journal(current) == (1, 1)
    images = {snapshot: files(snapshot) for snapshot in (earlier, current)}
    archive("restore", current, restored.store)
    assert journal(restored.store) == (2, 2) and rows(restored.store) == after
    assert files(restored.store / "documents") == files(alpha.store / "documents") == {Path(digest): PAPER}
    for command in (("doctor",), ("stats",), ("search", "demo", "Second draft"), ("search", "demo", "First draft"),
                    ("history", source["uid"]), ("links", quoted["uid"]), ("links", claim["uid"])):
        answer = cli(restored.store, *command)
        assert answer == cli(alpha.store, *command) and bool(answer) == ("First draft" not in command), command
    assert len(cli(restored.store, "history", source["uid"])) == 2

    def retry(domain):
        """Serve a restored store, and send the request whose reply was lost once more."""
        domain.start()
        domain.open()
        agent = Agent(domain, "--allow-write")
        reply = agent.put("lost-1", lost)
        assert agent.put("lost-1", note("changed")) == REUSED
        assert agent.put("only-here", note("only here"))["revision"] == 1
        agent.close()
        domain.stop()
        assert cli(domain.store, "doctor")[0]["integrity"] == "ok"
        return reply

    assert retry(restored) == receipt
    assert len(rows(restored.store)["record"]) == len(after["record"]) + 1
    # A backup made before the write has no receipt for it, so the retry adds a different record there.
    outdated = Domain(tmp / "outdated", *alpha.grants)
    archive("restore", earlier, outdated.store)
    assert rows(outdated.store) == before
    assert retry(outdated)["uid"] != receipt["uid"]
    assert rows(alpha.store) == after and all(files(s) == image for s, image in images.items())
    print("PASS stopped backup and restore: equal and independent copies, and an earlier backup lacks later receipts")

    alpha.start()
    alpha.open()
    works()
    alpha.stop()
    beta.stop()
    titles = [r["title"] for r in cli(beta.store, "list", "demo", "-", "200")]
    assert titles == ["during-crash", "during-hold", "during-stop", "seed"]
    for domain in (alpha, beta):
        assert cli(domain.store, "doctor")[0]["integrity"] == "ok"
    for agent in agents:
        agent.close()
    assert not marker.exists(), "an agent fell back to the command"
    print("PASS final state: both libraries are sound and no agent went around its queue")
