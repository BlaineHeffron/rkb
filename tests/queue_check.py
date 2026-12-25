"""Run with python3 -I -B tests/queue_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue."""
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
import time

PATIENCE = 30


def request(path, project, request_id, record, wait=True):
    """Send one write. Gives (status, detail), or ("lost", "") if no whole reply came, so it may be stored."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(PATIENCE)
        s.connect(path)
        replies = s.makefile("rb")

        def reply():
            try:
                line = replies.readline().decode()
            except ConnectionError:
                line = ""
            if not line.endswith("\n"):
                return "lost", ""
            return tuple(line[:-1].split("\t", 1))

        try:
            s.sendall(f"rkb-queue/1\twrite\t{project}\t{request_id}\t{len(record)}\n".encode())
            first = reply()
            if first != ("go",):
                return first
            s.sendall(record)
        except ConnectionError:
            return reply()
        return reply() if wait else ("lost", "")


if sys.argv[1] == "client":
    print(json.dumps(request(*sys.argv[2:5], sys.argv[5].encode())))
    sys.exit()

rkb, queue = (str(Path(p).resolve()) for p in sys.argv[1:3])


def cli(*args, data=None):
    p = subprocess.run([rkb, "--store", str(store), *args], input=data, capture_output=True, timeout=PATIENCE)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def note(text, **more):
    return json.dumps(dict(kind="note", title=text, text="Synthetic", **more)).encode()


def arguments(sockets, peer=None):
    return [queue, "--store", str(store), "--socket-dir", str(sockets), "--peer-uid",
            str(os.getuid() if peer is None else peer), "--write", "demo", "--write", "ab"]


def refuses(text, *args):
    p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PATIENCE)
    assert p.returncode == 1 and text in p.stderr and p.stdout == "", p


class Service:
    def __init__(self):
        self.process = subprocess.Popen(arguments(run), stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.path = str(run / "queue.sock")
        assert self.line() == "ready, every project is held"

    def line(self):
        data = b""
        while not data.endswith(b"\n"):
            assert select.select([self.process.stdout], [], [], PATIENCE)[0], "no answer"
            byte = self.process.stdout.read(1)
            assert byte, "service ended"
            data += byte
        return data[:-1].decode()

    def tell(self, command):
        self.process.stdin.write(command.encode() + b"\n")
        return self.line()

    def ask(self, *args, **options):
        return request(self.path, *args, **options)

    def open(self):
        for project in ("demo", "ab"):
            assert self.tell("open " + project) == "open " + project


def insist(*args, **options):
    """Ask again while the project's share is full, which the service leaves to its clients."""
    while (reply := service.ask(*args, **options)) == ("not_run", "busy"):
        time.sleep(0.01)
    return reply


def receipt(reply, *statuses):
    assert reply[0] in (statuses or ("committed",)), reply
    return json.loads(reply[1])


with tempfile.TemporaryDirectory() as tmp:
    store, run = Path(tmp) / "store", Path(tmp) / "run"
    cli("init")
    for project in ("demo", "ab", "a", "closed"):
        cli("write", "seed-" + project, data=note("seed", project=project))
    service = Service()
    held = ("not_run", "project is held")
    assert service.ask("demo", "1", note("x")) == held
    assert service.tell("open closed") == "error: project is not in the policy"
    assert service.tell("other") == "error: unknown command, use open SLUG, hold SLUG or stop"
    service.open()
    assert service.ask("closed", "1", note("x")) == ("refused", "project is not writable")

    # Separate client processes: one request sent six times, then six edits of one revision.
    def client(args):
        p = subprocess.run([sys.executable, "-I", "-S", "-B", __file__, "client", service.path, *args],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=PATIENCE, check=True)
        return tuple(json.loads(p.stdout))

    same = note("same")
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        replies = list(pool.map(client, [("demo", "same", same.decode())] * 6))
        assert sorted(r[0] for r in replies) == ["committed"] + ["replayed"] * 5, replies
        assert len({r[1] for r in replies}) == 1
        first = receipt(replies[0], "committed", "replayed")
        edit = note("edited", uid=first["uid"], expected=1).decode()
        replies = list(pool.map(client, [("demo", f"edit-{i}", edit) for i in range(6)]))
    assert sorted(r[0] for r in replies) == ["committed"] + ["refused"] * 5, replies
    assert all(r[0] == "committed" or r[1].startswith("CONFLICT") for r in replies)

    # The command and the service share scoped receipts. Other scopes never do, even where the joined names match.
    replayed = subprocess.run([rkb, "--store", str(store), "--project", "demo", "--allow-write", "write", "same"],
                              input=same, capture_output=True, timeout=PATIENCE, check=True)
    assert json.loads(replayed.stdout) == [first]
    joined = receipt(service.ask("ab", "c", same))
    assert cli("--project", "a", "--allow-write", "write", "bc", data=same)[0] != joined
    assert receipt(service.ask("demo", "c", same)) != joined
    assert service.ask("ab", "c", note("other")) == ("refused", "request id reused with different data")

    # An evidence chain. Links name the exact revision, and show when it is no longer current.
    def add(request_id, kind, rel=None, to=None, **more):
        pins = [dict(to, rel=rel)] if rel else []
        record = dict(kind=kind, title=kind, text="Synthetic", pins=pins, **more)
        return service.ask("demo", request_id, json.dumps(record).encode())

    work = receipt(add("e1", "work"))
    passage = receipt(add("e2", "passage", "quotes", work, body={"locator": "p. 1"}))
    claim = receipt(add("e3", "claim", "basis", passage))
    receipt(add("e4", "check", "checks", claim, body={"outcome": "pass"}))
    assert receipt(add("e5", "work", uid=work["uid"], expected=1)) == dict(work, revision=2)
    assert add("e6", "passage", "quotes", work, body={"locator": "p. 1"}) == ("refused", "invalid or stale pin")
    links = {row["relation"]: row for row in cli("links", passage["uid"])}
    assert links["quotes"]["revision"] == 1 and links["quotes"]["stale"] == 1
    assert links["basis"]["uid"] == claim["uid"] and links["basis"]["stale"] == 0
    print("PASS concurrent client processes, duplicates, conflicts, request ids, pins and links")

    # Refused starts leave the running service alone.
    refuses("another queue service", *arguments(Path(tmp) / "second"))
    refuses("allowed peer", *arguments(Path(tmp) / "second", os.getuid() + 1))
    refuses("rkb-queue --store", queue, "--store", str(store))
    assert not (Path(tmp) / "second").exists()
    assert service.tell("hold demo") in ("drained demo", "draining demo 1")
    assert service.ask("demo", "same", same) == held
    assert receipt(service.ask("ab", "still", same))
    service.process.stdin.close()
    assert service.line() == "stopped" and service.process.wait(PATIENCE) == 0
    assert not run.exists()
    service = Service()
    assert service.ask("demo", "same", same) == held
    service.open()
    assert receipt(service.ask("demo", "same", same), "replayed") == first
    print("PASS refused starts, hold, clean stop and held restart")

    # A client that leaves without its reply cannot know. The same request always settles it, with one record.
    for i in range(20):
        assert insist("demo", f"lost-{i}", note(f"lost {i}"), wait=False)[0] == "lost"
    for i in range(20):
        reply = insist("demo", f"lost-{i}", note(f"lost {i}"))
        receipt(reply, "committed", "replayed")
        assert receipt(insist("demo", f"lost-{i}", note(f"lost {i}")), "replayed") == json.loads(reply[1])

    # Killed while clients are writing.
    names = [(project, f"{project}-{lane}-{i}") for i in range(200) for project in ("demo", "ab") for lane in range(4)]

    def burst(name):
        try:
            return name, insist(*name, note(name[1]))
        except (FileNotFoundError, ConnectionError):
            return name, ("absent", "")

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(burst, name) for name in names]
        done = concurrent.futures.as_completed(jobs, PATIENCE)
        for _ in range(20):
            next(done)
        service.process.kill()
        before = dict(job.result(PATIENCE) for job in jobs)
    assert service.process.wait(PATIENCE) == -9
    counts = {status: sum(r[0] == status for r in before.values()) for status in ("committed", "lost", "absent")}
    assert counts["committed"] and counts["absent"] and sum(counts.values()) == len(names), counts

    # The socket directory of a killed service must be removed by hand.
    refuses("socket directory exists", *arguments(run))
    shutil.rmtree(run)
    service = Service()
    assert service.ask(*names[0], note(names[0][1])) == held
    service.open()
    for name in names:
        status, detail = before[name]
        if status == "committed":
            assert service.ask(*name, note(name[1])) == ("replayed", detail)
        elif status == "lost":
            receipt(service.ask(*name, note(name[1])), "committed", "replayed")
    assert service.tell("stop") == "stopped" and service.process.wait(PATIENCE) == 0
    titles = {}
    for project in ("demo", "ab"):
        for offset in range(0, 2000, 200):
            for row in cli("list", project, "-", "200", str(offset)):
                titles[row["title"]] = titles.get(row["title"], 0) + 1
    for name in names:
        assert titles.get(name[1], 0) == (before[name][0] != "absent"), name
    assert all(titles[f"lost {i}"] == 1 for i in range(20))
    assert cli("doctor")[0]["integrity"] == "ok"
    print("PASS lost replies, kill, leftover socket, held restart and settled retries")
