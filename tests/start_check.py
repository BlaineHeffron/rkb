"""Run with python3 -I -B tests/start_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue.

Exercises rkb-start with the real rkb, rkb-queue and rkb-mcp on synthetic stores. This plays the service manager: it
receives the readiness message, sends SIGTERM only to the launcher, and kills with SIGKILL. No real service manager takes
part, except that systemd-analyze reads the unit file. A reboot is played by a marker that names another boot. It needs a
directory that only you can change, up to the root: XDG_RUNTIME_DIR, or else your home.
"""
import configparser
import contextlib
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

PATIENCE = 40
tools = Path(__file__).resolve().parent.parent / "tools"
START, UNIT = str(tools / "rkb-start"), tools / "rkb@.service"
done = 0


def passed(text):
    global done
    done += 1
    print("PASS", text, flush=True)


def until(condition):
    end = time.monotonic() + PATIENCE
    while not condition():
        assert time.monotonic() < end, "too late"
        time.sleep(0.01)


def script(path, text):
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o700)
    return str(path)


@contextlib.contextmanager
def locked(store):
    fd = os.open(store, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def is_free(store):
    try:
        with locked(store):
            return True
    except BlockingIOError:
        return False


class Library:
    """A store, its configuration and its launcher."""

    def __init__(self, name):
        self.store, self.run = w / "stores" / name, w / "run" / f"rkb-{name}"
        self.marker = Path(f"{self.store}.unclean")
        self.config = w / "config" / f"{name}.json"
        self.rkb("init")
        self.rkb("write", "seed", data=dict(kind="note", title="seed", text="Synthetic", project="demo"))
        self.values = dict(rkb=str(programs / "rkb"), rkb_queue=str(programs / "rkb-queue"), store=str(self.store),
                           store_identity="", socket_dir=str(self.run), project="demo")
        self.pin()

    def pin(self, **changes):
        m = os.lstat(self.store)
        device = subprocess.run(["stat", "-f", "-c", "%i", self.store], capture_output=True, text=True, check=True).stdout
        self.values["store_identity"] = f"{device.strip()} {m.st_ino}"
        self.configure(**changes)

    def configure(self, **changes):
        self.config.write_text(json.dumps({**self.values, **changes}))

    def rkb(self, *args, data=None):
        p = subprocess.run([programs / "rkb", "--store", self.store, *args], input=data and json.dumps(data),
                           capture_output=True, text=True, timeout=PATIENCE)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)

    def titles(self):
        with locked(self.store):
            assert self.rkb("doctor")[0]["integrity"] == "ok"
            pages = (self.rkb("list", "demo", "-", "200", str(n)) for n in range(0, 1000, 200))
            return [r["title"] for page in pages for r in page]

    def notes(self):
        return sorted(self.store.parent.glob(self.store.name + ".note-*"))

    def launch(self):
        self.address = w / f"notify-{time.monotonic_ns()}"
        self.manager = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.manager.bind(str(self.address))
        self.log = open(f"{self.address}.log", "w+")
        self.process = subprocess.Popen([sys.executable, "-I", "-S", "-B", START, str(self.config)],
                                        env={"NOTIFY_SOCKET": str(self.address)}, stdin=subprocess.DEVNULL,
                                        stdout=self.log, stderr=self.log)

    def ready(self):
        """Wait for the readiness message or the end, and tell which came."""
        until(lambda: self.said() or self.process.poll() is not None)
        return self.told or self.said()

    told = False

    def said(self):
        if select.select([self.manager], [], [], 0)[0]:
            assert self.manager.recv(100) == b"READY=1"
            self.told = True
        return self.told

    def start(self):
        self.told = False
        self.launch()
        assert self.ready(), self.output()
        assert self.marker.exists()

    def output(self):
        self.log.seek(0)
        return self.log.read()

    def queue(self):
        """The queue's process: the launcher's only child."""
        (child,) = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children").read_text().split()
        return int(child)

    def end(self, code=0):
        assert self.process.wait(PATIENCE) == code, self.output()

    def stop(self):
        self.process.terminate()
        self.end()
        assert not self.marker.exists() and not os.path.lexists(self.run) and is_free(self.store)

    def refuses(self, why, stopped=True):
        """A start fails, says why, is never ready, and changes nothing. The store's files are read only if it is known
        to be stopped, and after a crash only once it is copied."""
        def state():
            # Opening the store for a check may leave an empty write-ahead log and its index.
            files = {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file() and p.name != "store.db-shm"
                     and p.stat().st_size} if stopped else None
            return files, os.path.lexists(self.run), self.marker.exists(), self.notes()
        before, running = state(), dict(self.__dict__)
        self.told = False
        self.launch()
        assert not self.ready()
        self.end(1)
        assert why in self.output(), self.output()
        after = state()
        assert after == before, why
        self.refusal = self.output()
        self.__dict__.update({k: running[k] for k in ("process", "log", "manager", "address", "told") if k in running})


class Agent:
    """One rkb-mcp, connected through the socket."""

    def __init__(self, library, *extra, project="demo"):
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(tools / "rkb-mcp"), "--socket", str(library.run / "queue.sock"),
             "--project", project, *extra], env={"RKB_HOME": "/absent"}, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def ask(self, method, **params):
        self.process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode() + b"\n")
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        return reply["result"] if "result" in reply else reply["error"]["code"]

    def scope(self):
        """The scope from the handshake, or None if the server served nothing."""
        out, err = self.process.communicate(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n', PATIENCE)
        if self.process.returncode:
            assert (out, err) == (b"", b"rkb-mcp: project scope unavailable\n"), err
            return None
        return json.loads(out)["result"]["capabilities"]["experimental"]["rkb/project-scope"]

    def call(self, name, **arguments):
        reply = self.ask("tools/call", name="rkb_" + name, arguments=arguments)
        if type(reply) is int:
            return reply
        text = reply["content"][0]["text"]
        return text if reply.get("isError") else json.loads(text)

    def put(self, title):
        return self.call("write", request_id="id-" + title, record=dict(kind="note", title=title, text="Synthetic"))

    def close(self):
        self.process.communicate(timeout=PATIENCE)


def recover(library, rkb="rkb"):
    """Steps 2 to 4 of the runbook's recovery, with its own commands and the note that the marker names. Each step needs
    the one before: copy, check, move."""
    env = {"PATH": "/usr/bin", "RKB": str(programs / rkb), "STORE": str(library.store), "RUN": str(library.run),
           "NOTE": library.marker.read_text().splitlines()[0], "TIME": str(time.monotonic_ns())}
    p = subprocess.run(["sh", "-c", r'''
KEEP="$STORE.crash-$TIME"
flock -n "$STORE" sh -c 'mkdir -m 700 "$2" && cp -a "$1" "$2/store"' sh "$STORE" "$KEEP" && echo copied || exit 1
found=$(flock -n "$STORE" "$RKB" --store "$STORE" doctor) || exit 1
case $found in *'"integrity":"ok"'*) echo sound;; *) exit 1;; esac
STALE="$RUN.stale-$TIME"
flock -n "$STORE" sh -c '
  store=$1 run=$2 note=$3 stale=$4
  gone() { [ ! -e "$1" ] && [ ! -L "$1" ]; }
  noted() {
    now=$(stat -c "%i %u %a %F" -- "$store" "$1" "$1/queue.sock") && old=$(cut -d " " -f 2- -- "$note") && [ "$now" = "$old" ]
  }
  [ -d "${run%/*}" ] && [ -x "${run%/*}" ] || exit 1
  if gone "$run"; then echo absent; exit 0; fi
  noted "$run" && [ "$(ls -A -- "$run")" = queue.sock ] && gone "$stale" || exit 1
  mv -T -n -- "$run" "$stale" && gone "$run" && noted "$stale" && echo moved
' sh "$STORE" "$RUN" "$NOTE" "$STALE"
'''], env=env, capture_output=True, text=True, timeout=PATIENCE)
    return p.stdout


READ, WRITE = {"version": 1, "project": "demo"}, {"version": 2, "project": "demo", "access": "write"}

os.umask(0o077)
scratch = tempfile.TemporaryDirectory(dir=os.environ.get("XDG_RUNTIME_DIR") or Path.home(), prefix="rkb-start-check-")
w = Path(scratch.name).resolve()
programs = w / "programs"
for folder in ("programs", "stores", "run", "config"):
    (w / folder).mkdir()
for name, source in zip(("rkb", "rkb-queue"), sys.argv[1:3], strict=True):
    shutil.copyfile(source, programs / name)
    (programs / name).chmod(0o700)

# The unit file.
unit = configparser.ConfigParser(delimiters="=", comment_prefixes="#", interpolation=None)
unit.optionxform = str
unit.read(UNIT)
service = unit["Service"]
assert (service["Type"], service["NotifyAccess"], service["Restart"], service["KillMode"]) == (
    "notify", "main", "no", "mixed")
units, home = w / "units", w / "home"
(home / ".local/lib/rkb").mkdir(parents=True)
units.mkdir()
shutil.copyfile(START, home / ".local/lib/rkb/rkb-start")
shutil.copyfile(UNIT, units / "rkb@.service")
if shutil.which("systemd-analyze"):
    p = subprocess.run(["systemd-analyze", "--user", "--man=no", "--generators=no", "verify", str(units / "rkb@demo.service")],
                       env={"HOME": str(home), "XDG_RUNTIME_DIR": str(w / "run"), "SYSTEMD_LOG_LEVEL": "warning"},
                       capture_output=True, text=True, timeout=PATIENCE)
    print("systemd-analyze verify:", p.returncode, (p.stdout + p.stderr).strip() or "no message")
    assert p.returncode == 0
passed("unit file")

# Clean start, scopes, one write and read, clean stop, restart.
a = Library("alpha")
a.start()
assert (a.run / "queue.sock").is_socket()
(first,) = a.notes()
paths = [str(a.store), str(a.run), str(a.run / "queue.sock")]
assert first.read_text() == subprocess.run(["stat", "-c", "%d %i %u %a %F", "--", *paths], capture_output=True,
                                           text=True, check=True).stdout
assert not is_free(a.store)
assert Agent(a).scope() == READ and Agent(a, "--allow-write").scope() == WRITE
assert Agent(a, project="other").scope() is None
writer, reader = Agent(a, "--allow-write"), Agent(a)
receipt = writer.put("one")
assert receipt[0]["revision"] == 1
assert reader.call("show", uid=receipt[0]["uid"])[0]["title"] == "one"
assert type(reader.put("two")) is int
assert "rkb_write" not in {t["name"] for t in reader.ask("tools/list")["tools"]}
a.refuses("did not end cleanly", stopped=False)
assert reader.call("show", uid=receipt[0]["uid"])[0]["title"] == "one"
a.stop()
assert sorted(a.titles()) == ["one", "seed"]
a.start()
assert reader.call("show", uid=receipt[0]["uid"])[0]["title"] == "one" and writer.put("one") == receipt
assert len(a.notes()) == 2
a.stop()
writer.close()
reader.close()
passed("clean start, scopes, write and read, separate grants, note, stop and restart")

# A stop while writes arrive: every acknowledged write is stored.
a.start()
agents = [Agent(a, "--allow-write") for _ in range(4)]
for agent in agents:
    agent.ask("ping")
stored = []
for i in range(400):
    if i == 200:
        a.process.terminate()
    title = f"busy-{i}"
    reply = agents[i % 4].put(title)
    if type(reply) is list:
        stored.append(title)
    elif i > 200:
        break
a.end()
assert not a.marker.exists() and not a.run.exists()
assert len(stored) >= 200 and set(stored) <= set(a.titles())
for agent in agents:
    agent.close()
passed("stop during writes: clean, and nothing acknowledged is lost")

# A stop at any time during startup is clean.
slow = script(programs / "slow", f'case "$*" in *doctor*) echo > {w}/doctor; read x < {w}/gate;; esac\n'
                                 f'exec {programs}/rkb "$@"\n')
os.mkfifo(w / "gate")
a.configure(rkb=slow)
a.told = False
a.launch()
until((w / "doctor").exists)
assert not is_free(a.store)
a.process.terminate()
(w / "gate").write_text("go\n")
a.end()
assert not a.said() and not a.marker.exists() and not a.run.exists() and is_free(a.store)
# Killed during the check, the command still holds the lock until it has ended too.
(w / "doctor").unlink()
a.launch()
until((w / "doctor").exists)
a.process.kill()
a.end(-signal.SIGKILL)
assert not is_free(a.store) and not a.marker.exists()
(w / "gate").write_text("go\n")
until(lambda: is_free(a.store))
a.configure()
for pause in range(0, 100, 5):
    a.told = False
    a.launch()
    time.sleep(pause / 1000)
    a.process.terminate()
    # Before Python has set its handlers, the signal just ends it.
    assert a.process.wait(PATIENCE) in (0, -signal.SIGTERM), a.output()
    assert not a.marker.exists() and not a.run.exists() and is_free(a.store)
passed("stop at any time during startup")

# Refusals that must leave everything as it was.
a.configure(store_identity="1 1")
a.refuses("not the one in store_identity")
a.configure(project="other")
a.refuses("rkb projects failed")
a.configure(extra="x")
a.refuses("exactly these texts")
a.configure(project="demo\nstop")
a.refuses("exactly these texts")
a.configure()
a.config.chmod(0o640)
a.refuses("wrong type, owner or mode")
a.config.chmod(0o600)
real = a.config
a.config = w / "config" / "link.json"
a.config.symlink_to(real)
a.refuses("not a canonical absolute path")
a.config = real
a.store.chmod(0o750)
a.refuses("wrong type, owner or mode")
a.store.chmod(0o700)
(w / "link").symlink_to(w / "stores")
a.configure(store=str(w / "link" / "alpha"))
a.refuses("not a canonical absolute path")
a.configure(store=str(a.store) + "/")
a.refuses("not a canonical absolute path")
a.configure()
for path, extra, why in ((w / "run", 0o020, "wrong type"), (w / "stores", 0o020, "wrong type"),
                         (programs / "rkb", 0o020, "wrong type"), (programs / "rkb-queue", 0o002, "wrong type"),
                         (programs, 0o020, "others could change"), (w, 0o020, "others could change"),
                         (w, 0o002, "others could change"), (w / "config", 0o010, "wrong type")):
    path.chmod(0o700 | extra)
    a.refuses(why)
    path.chmod(0o700)
a.config.write_text(a.config.read_text().replace("{", '{"project": "other", ', 1))
a.refuses("repeats a field")
a.configure()
a.configure(socket_dir=str(w / "run" / ("x" * 100)))
a.refuses("unusable socket_dir")
a.configure()
a.run.mkdir()
a.refuses("socket directory exists")
a.run.rmdir()
a.run.symlink_to("/absent")
a.refuses("socket directory exists")
a.run.unlink()
with locked(a.store):
    a.refuses("store is in use")
a.marker.write_text("")
a.refuses("did not end cleanly")
a.marker.unlink()
passed("refusals: configuration, identity, project, paths, modes, stale socket, lock and marker")

# Damage.
b = Library("beta")
database = b.store / "store.db"
image = database.read_bytes()
database.write_bytes(image[:4096] + b"\xff" * 4096 + image[8192:])
b.refuses("rkb-start:")
assert "doctor failed" in b.refusal or "damaged" in b.refusal, b.refusal
database.write_bytes(image)
b.start()
b.stop()
passed("damaged store refused")

# Answers of the queue that are not as expected. Only the queue is a stand-in here.
for name, text, why, marker in (
        ("silent", "exit 1\n", "did not end cleanly", True),
        ("closed", f"echo 'ready, every project is held'; mkdir {b.run}; exit 1\n", "did not end cleanly", True),
        ("other", "echo surprise; read x; echo stopped\n", "unexpected answer", False),
        ("halted", "echo 'ready, every project is held'; read x; read x; exit 1\n", "did not end cleanly", True)):
    b.configure(rkb_queue=script(programs / name, text))
    b.told = False
    b.launch()
    assert not b.ready()
    b.end(1)
    assert why in b.output() and b.marker.exists() == marker, (name, b.output())
    shutil.rmtree(b.run, ignore_errors=True)
    b.marker.unlink(missing_ok=True)
b.configure()
# The real queue refuses to open while its project is unknown to it, so let a wrapper ask for another one.
b.configure(rkb_queue=script(programs / "wrong", f"""read_all() {{ while read -r x; do
 case $x in open*) echo 'open absent';; *) echo "$x";; esac; done; }}
read_all | {programs}/rkb-queue "$@"
"""))
b.told = False
b.launch()
assert not b.ready()
b.end(1)
assert "unexpected answer" in b.output() and not b.marker.exists() and not b.run.exists(), b.output()
b.configure()
# A marker that was moved and replaced is not ours: neither file is removed, and nothing is opened.
aside = Path(f"{b.marker}.aside")
b.configure()
b.start()
b.marker.rename(aside)
b.marker.write_text("another file")
b.process.terminate()
b.end(1)
assert "file was replaced" in b.output() and b.marker.read_text() == "another file" and aside.exists()
assert not b.run.exists()
b.marker.unlink()
aside.unlink()
b.configure(rkb_queue=script(programs / "swap", f"mv {b.marker} {aside}; echo another file > {b.marker}\n"
                                                f'exec {programs}/rkb-queue "$@"\n'))
b.told = False
b.launch()
assert not b.ready()
b.end(1)
assert "file was replaced" in b.output() and b.marker.read_text() == "another file\n" and aside.exists(), b.output()
assert not b.run.exists()
b.marker.unlink()
aside.unlink()
# If the end cannot be confirmed, because the socket's parent cannot be searched, the marker stays.
b.configure(rkb_queue=script(programs / "hidden", f'{programs}/rkb-queue "$@"; code=$?; chmod 0 {w}/run; exit $code\n'))
b.start()
b.process.terminate()
b.end(1)
(w / "run").chmod(0o700)
assert "Permission denied" in b.output() and b.marker.exists() and not b.run.exists(), b.output()
b.marker.unlink()
b.configure()
passed("failed starts are never ready, and only a confirmed clean end removes the marker")

# Only one of several simultaneous starts wins.
others = []
for i in range(6):
    other = object.__new__(Library)
    other.__dict__.update(b.__dict__, told=False)
    other.launch()
    others.append(other)
until(lambda: sum(o.said() for o in others) + sum(o.process.poll() is not None for o in others) == 6)
(winner,) = [o for o in others if o.told]
assert all(o.process.returncode == 1 for o in others if o is not winner)
assert Agent(b).scope() == READ
winner.stop()
passed("one winner among simultaneous starts")

# The launcher is killed: the queue sees the end of its input and stops by itself, but the marker stays.
b.start()
b.process.kill()
b.end(-signal.SIGKILL)
until(lambda: is_free(b.store) and not b.run.exists())
b.refuses("did not end cleanly", stopped=False)
b.marker.unlink()
passed("launcher killed: marker kept, next start refused")

# The queue is killed: recover with the runbook's own shell commands, and repeat an uncertain write.
b.start()
writer = Agent(b, "--allow-write")
receipt = writer.put("kept")
os.kill(b.queue(), signal.SIGKILL)
b.end(1)
assert b.marker.exists() and b.run.exists() and "recover first" in b.output()
b.refuses("did not end cleanly", stopped=False)
assert recover(b) == "copied\nsound\nmoved\n"
# As after a reboot, the socket directory is gone. The marker alone still refuses.
b.refuses("did not end cleanly")
assert "kept" in b.titles()
b.marker.unlink()
b.start()
assert writer.put("kept") == receipt
b.stop()
writer.close()
assert b.titles().count("kept") == 1
passed("queue killed: refusal, runbook recovery and one durable write")

# Killed before the note is written: older notes do not count, and nothing is moved.
b.configure(rkb_queue=script(programs / "mute", f'exec {programs}/rkb-queue "$@" 3>&1 >/dev/null\n'))
older = b.notes()
b.told = False
b.launch()
until((b.run / "queue.sock").exists)
queue = b.queue()
b.process.send_signal(signal.SIGSTOP)
os.kill(queue, signal.SIGKILL)
b.process.kill()
b.end(-signal.SIGKILL)
until(lambda: is_free(b.store))
assert older and b.notes() == older and Path(b.marker.read_text().splitlines()[0]) not in older
assert recover(b) == "copied\nsound\n" and (b.run / "queue.sock").exists()
b.refuses("did not end cleanly")
shutil.rmtree(b.run)  # only this test knows whose it is
b.marker.unlink()
b.configure()
passed("killed before the note: an older note is not used and nothing is moved")

# Both killed at once, as after the stop timeout or a power loss.
b.start()
queue = b.queue()
b.process.send_signal(signal.SIGSTOP)
os.kill(queue, signal.SIGKILL)
b.process.kill()
b.end(-signal.SIGKILL)
until(lambda: is_free(b.store))
assert b.run.exists()
b.refuses("did not end cleanly", stopped=False)
# Without the copy or a good check, nothing is moved.
with locked(b.store):
    assert recover(b) == "" and (b.run / "queue.sock").exists()
script(programs / "failing", "exit 1\n")
script(programs / "unsound", "echo '[]'\n")
for stand_in in ("failing", "unsound"):
    assert recover(b, stand_in) == "copied\n" and (b.run / "queue.sock").exists() and b.marker.exists()
assert recover(b) == "copied\nsound\nmoved\n"
b.marker.unlink()
b.start()
b.stop()
passed("both killed: marker and socket directory kept, next start refused")

# Recovery by --recover, or by a start after a reboot if the configuration allows that.
EARLIER = "00000000-0000-4000-8000-000000000000"


def crash(library, boot=EARLIER):
    """Kill the launcher and the queue at once, and let the marker name this boot, or none."""
    queue = library.queue()
    library.process.send_signal(signal.SIGSTOP)
    os.kill(queue, signal.SIGKILL)
    library.process.kill()
    library.end(-signal.SIGKILL)
    until(lambda: is_free(library.store))
    note, _ = library.marker.read_text().splitlines()
    if boot != "this":
        library.marker.write_text(note + "\n" + (boot and boot + "\n"))
    return Path(note)


def kept(library, what):
    return set(library.store.parent.glob(f"{library.store.name}.{what}-*"))


def everything():
    """Every file and directory of every library, with its identity and content."""
    return {p: (p.lstat().st_ino, p.lstat().st_mode, p.read_bytes() if p.is_file() else None)
            for root in (w / "stores", w / "run") for p in root.rglob("*")}


def recovery(library):
    return subprocess.run([sys.executable, "-I", "-S", "-B", START, "--recover", str(library.config)],
                          capture_output=True, text=True, timeout=PATIENCE)


def untouched(library, why, asked=True):
    """A start refuses and changes nothing at all. So does --recover, if `asked`."""
    before = everything()
    library.refuses(why)
    if asked:
        p = recovery(library)
        assert p.returncode == 1 and why in p.stderr and p.stdout == "", p
    assert everything() == before, why


def contents(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


d = Library("delta")
# Unless the configuration says otherwise, a reboot changes nothing: the operator recovers.
d.start()
crash(d)
untouched(d, "did not end cleanly", asked=False)
d.configure(after_reboot="yes")
untouched(d, "after_reboot must be")
d.configure(after_reboot="stop")
untouched(d, "did not end cleanly", asked=False)
assert recovery(d).returncode == 0
d.values["after_reboot"] = "recover"
d.configure()
passed("reboot: refused by default")

# Allowed, a start recovers, also if the device has another number. Directories that look like copies count for nothing.
d.start()
writer = Agent(d, "--allow-write")
receipt = writer.put("before")
note = crash(d)
# A write that only the write-ahead log holds.
subprocess.run([sys.executable, "-I", "-c", """import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("pragma wal_autocheckpoint=0")
db.execute("update project set title='Only in the log'")
os._exit(0)""", str(d.store / "store.db")], check=True)
rows = note.read_text().splitlines()
note.write_text("".join("1 " + x.split(" ", 1)[1] + "\n" for x in rows))
tag = note.name.rpartition("-")[2]
empty, partial = (Path(f"{d.store}.crash-{tag}{end}") for end in ("", ".part"))
staged = Path(f"{d.store}.part-unknown")
for folder in (empty, partial, staged):
    folder.mkdir()
for folder in (partial, staged):
    (folder / "sentinel").write_text("not ours")
before, left, socket_id = kept(d, "crash"), contents(d.store), (d.run / "queue.sock").lstat().st_ino
recovered = kept(d, "recovered")
assert left[Path("store.db-wal")] and left[Path("store.db-shm")]
d.start()
(copy,) = kept(d, "crash") - before
assert contents(copy) == {Path("store") / name: data for name, data in left.items()}
assert os.listdir(empty) == [] and (partial / "sentinel").read_text() == (staged / "sentinel").read_text() == "not ours"
assert kept(d, "part") == {staged}
(marker,) = kept(d, "recovered") - recovered
assert marker.read_text() == f"{note}\n{EARLIER}\n"
assert socket_id in {(p / "queue.sock").lstat().st_ino for p in d.run.parent.glob(d.run.name + ".stale-*")}
assert writer.put("before") == receipt and writer.put("after")[0]["revision"] == 1
d.stop()
writer.close()
assert sorted(d.titles()) == ["after", "before", "seed"]
# The copy is a store that works, with what was only in the log.
shutil.copytree(copy / "store", w / "copied")
found = [json.loads(subprocess.run([programs / "rkb", "--store", w / "copied", command], capture_output=True, check=True).stdout)[0]
         for command in ("doctor", "projects")]
assert found[0]["integrity"] == "ok" and found[1]["title"] == "Only in the log"
passed("reboot: a verified copy with the log, other copies and staging left alone, and service resumed")

# As with a socket directory in XDG_RUNTIME_DIR, which a reboot empties.
d.start()
crash(d)
shutil.rmtree(d.run)
d.start()
passed("reboot without a socket directory")

# A marker that is not whole proves no reboot, whoever asks.
note = crash(d)
for text in ("", f"{note}", f"{note}\na\n", f"{note}\n{EARLIER}", f"{note}\n{EARLIER[:-1]}\n", f"{note}\n\n",
             f"{note}\n{EARLIER.replace('0', 'A')}\n", f"{note}\n{EARLIER}\nmore\n", f"{note}\r\n{EARLIER}\r\n",
             f"/etc/passwd\n{EARLIER}\n", f"{note}/../x\n{EARLIER}\n", f"\n{EARLIER}\n", f"{EARLIER}\n"):
    d.marker.write_text(text)
    untouched(d, "its marker is not whole")
d.marker.write_text(f"{note}\n{EARLIER}\n")
d.marker.chmod(0o640)
untouched(d, "wrong type, owner or mode")
d.marker.chmod(0o600)
passed("a torn or malformed marker is kept and refused")

# The note must describe the store, the socket directory and the socket.
good = note.read_text()
one, two, three = good.splitlines()


def other(row, field, value="7"):
    return " ".join(value if i == field else x for i, x in enumerate(row.split()))


strange = "the note of the last run does not describe"
for rows in ([other(one, 1), two, three], [one, other(two, 1), three], [one, two, other(three, 1)],
             [other(one, 2), two, three], [one, other(two, 3), three], [one, two, other(three, 4, "directory")],
             [other(one, 0), two, three], [one, two, other(three, 0)], [one, two], [one, two, three, three],
             [two, one, three], []):
    note.write_text("".join(row + "\n" for row in rows))
    untouched(d, strange)
note.write_text(good[:-1])
untouched(d, strange)
note.write_text(good)
(d.run / "more").touch()
untouched(d, strange)
(d.run / "more").unlink()
note.rename(w / "note")
untouched(d, strange)
(w / "note").rename(note)
# Within one boot no device has a new number.
note.write_text("".join(other(row, 0) + "\n" for row in (one, two, three)))
d.marker.write_text(f"{note}\n{Path('/proc/sys/kernel/random/boot_id').read_text()}")
p = recovery(d)
assert p.returncode == 1 and strange in p.stderr, p
note.write_text(good)
d.marker.write_text(f"{note}\n{EARLIER}\n")
with locked(d.store):
    untouched(d, "store is in use")
# The store's row counts without a socket directory too.
shutil.copytree(d.run, w / "aside", ignore=lambda *_: ["queue.sock"])
shutil.rmtree(d.run)
note.write_text("".join(row + "\n" for row in (other(one, 1), two, three)))
untouched(d, strange)
note.write_text(good)
d.start()
passed("a note that does not describe all three is refused, and nothing moves")

# Interrupted recoveries. Killed after the copy, the next one makes its own. What cannot be copied stops it.
crash(d)
copies = kept(d, "crash")
slow = script(programs / "slow", f'case "$*" in *doctor*) echo > {w}/doctor; read x < {w}/gate;; esac\n'
                                 f'exec {programs}/rkb "$@"\n')
(w / "doctor").unlink(missing_ok=True)
d.configure(rkb=slow)
d.launch()
until((w / "doctor").exists)
d.process.kill()
d.end(-signal.SIGKILL)
(w / "gate").write_text("go\n")
until(lambda: is_free(d.store))
assert d.marker.exists() and (d.run / "queue.sock").exists() and len(kept(d, "crash") - copies) == 1
d.configure()
os.mkfifo(d.store / "pipe")
d.told = False
d.launch()
assert not d.ready()
d.end(1)
assert "special file" in d.output() and d.marker.exists() and len(kept(d, "crash") - copies) == 1
(d.store / "pipe").unlink()
# Killed between the two moves.
d.run.rename(w / "run" / "moved")
d.start()
assert len(kept(d, "crash") - copies) == 2
crash(d)
database = d.store / "store.db"
image = database.read_bytes()
database.write_bytes(image[:4096] + b"\xff" * 4096 + image[8192:])
d.told = False
d.launch()
assert not d.ready()
d.end(1)
assert d.marker.exists() and (d.run / "queue.sock").exists() and len(kept(d, "crash") - copies) == 3
database.write_bytes(image)
d.start()
d.stop()
passed("interrupted recovery, an odd file or a damaged store: the marker stays until a recovery is complete")

# Within one boot, and for markers of earlier versions, only the operator can ask, and that does not start the queue.
d.start()
p = recovery(d)
assert p.returncode == 1 and "store is in use" in p.stderr and d.marker.exists()
d.stop()
for boot in ("this", ""):
    d.start()
    crash(d, boot)
    untouched(d, "did not end cleanly", asked=False)
    p = recovery(d)
    assert p.returncode == 0 and p.stdout.endswith("ready to start\n"), p
    assert not d.marker.exists() and not d.run.exists() and is_free(d.store)
# Before the note is written there may be nothing to explain. Only the operator goes on then.
d.start()
note = crash(d)
shutil.rmtree(d.run)
note.rename(w / "unwritten")
untouched(d, strange, asked=False)
assert recovery(d).returncode == 0
d.start()
d.stop()
p = recovery(d)
assert (p.returncode, p.stdout) == (0, "ready to start\n")
passed("--recover within one boot, for an older marker and without a note")

# An inbox outside the store reaches the queue.
folder = w / "downloads"
folder.mkdir()
d.configure(inbox=str(folder))
d.start()
writer = Agent(d, "--allow-write")
reply = writer.ask("tools/call", name="rkb_inbox", arguments={})
assert [json.loads(x["text"]) for x in reply["content"]] == [[], {"folder": str(folder)}]
writer.close()
d.stop()
folder.chmod(0o770)
d.told = False
d.launch()
assert not d.ready()
d.end(1)
assert "an inbox must be" in d.output()
passed("inbox outside the store")
print(done, "groups passed")
scratch.cleanup()
