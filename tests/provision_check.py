"""Run with python3 -I -B tests/provision_check.py /absolute/path/to/rkb /absolute/path/to/rkb-queue.

Exercises rkb-provision with the real rkb, rkb-queue, rkb-mcp and rkb-start on synthetic repositories, stores and maps.
This plays the user manager: a stand-in for systemctl, first in PATH, hands its arguments to this process, which reads the
unit file and runs what it names. The real systemctl is never called. Needs git, and a directory that only you can
change, up to the root: XDG_RUNTIME_DIR, or else your home.
"""
import configparser
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

PATIENCE = 40
tools = Path(__file__).resolve().parent.parent / "tools"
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


os.umask(0o077)
scratch = tempfile.TemporaryDirectory(dir=os.environ.get("XDG_RUNTIME_DIR") or Path.home(), prefix="rkb-provision-check-")
w = Path(scratch.name).resolve()
home, bin_, repos, maps = w / "home", w / "bin", w / "repos", w / "maps"
installed, configs, stores, run = home / ".local/lib/rkb", home / ".config/rkb", home / ".local/share/rkb-stores", w / "run"
for folder in (installed, configs, stores, run, bin_, repos, maps):
    folder.mkdir(parents=True)
for name, source in (("rkb", sys.argv[1]), ("rkb-queue", sys.argv[2]),
                     *((x, tools / x) for x in ("rkb-mcp", "rkb-start", "rkb-provision"))):
    shutil.copyfile(source, installed / name)
    (installed / name).chmod(0o700)
(bin_ / "systemctl").write_text(f"""#!{sys.executable} -ISB
import json, os, socket, sys
s = socket.socket(socket.AF_UNIX)
s.connect({str(w / "manager")!r})
s.sendall(json.dumps([sys.argv[1:], dict(os.environ)]).encode() + b"\\n")
code, said = json.loads(s.makefile().readline())
sys.stdout.write(said)
sys.exit(code)
""")
(bin_ / "systemctl").chmod(0o700)
ENV = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(home), "XDG_RUNTIME_DIR": str(run), "LANG": "C.UTF-8"}


class Manager:
    """The user manager, for instances of rkb@.service."""

    def __init__(self):
        unit = configparser.ConfigParser(delimiters="=", comment_prefixes="#", interpolation=None)
        unit.optionxform = str
        unit.read(tools / "rkb@.service")
        self.command = unit["Service"]["ExecStart"]
        self.running, self.enabled, self.failed, self.calls = {}, set(), set(), []
        self.hooks = {}  # what to do before a verb. An exit status given back replaces the verb.
        self.loaded = "loaded"
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(w / "manager"))
        self.server.listen(20)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            threading.Thread(target=self.answer, args=[self.server.accept()[0]], daemon=True).start()

    def answer(self, connection):
        with connection, connection.makefile() as f:
            (user, verb, *options, unit), env = json.loads(f.readline())
            assert user == "--user" and env["XDG_RUNTIME_DIR"] == str(run) and unit.startswith("rkb@")
            name = unit.removeprefix("rkb@").removesuffix(".service")
            self.calls.append((verb, name))
            code = self.hooks[verb](name) if verb in self.hooks else None
            said = ""
            if code is None:
                said = getattr(self, verb)(name) or ""
                code = int(verb == "start" and not self.active(name))
            with contextlib.suppress(BrokenPipeError):
                connection.sendall(json.dumps([code, said]).encode() + b"\n")

    def active(self, name):
        return name in self.running and self.running[name].poll() is None

    def start(self, name):
        if self.active(name):
            return
        address = w / f"notify-{time.monotonic_ns()}"
        argv = self.command.replace("%h", str(home)).replace("%E", str(home / ".config")).replace("%i", name).split()
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ready, open(w / f"{name}.log", "a") as log:
            ready.bind(str(address))
            p = self.running[name] = subprocess.Popen(argv, env={"NOTIFY_SOCKET": str(address)}, stdin=subprocess.DEVNULL,
                                                      stdout=log, stderr=log)
            while p.poll() is None:
                if select.select([ready], [], [], 0.01)[0]:
                    assert ready.recv(100) == b"READY=1"
                    self.failed.discard(name)
                    return
            self.failed.add(name)

    def stop(self, name):
        if name in self.running:
            self.running[name].terminate()
            self.running[name].wait(PATIENCE)

    def enable(self, name):
        self.enabled.add(name)

    def disable(self, name):
        self.enabled.discard(name)

    def show(self, name):
        active = "active" if self.active(name) else "failed" if name in self.failed else "inactive"
        return (f"UnitFileState={'enabled' if name in self.enabled else 'disabled'}\nLoadState={self.loaded}\n"
                f"ActiveState={active}\n")


manager = Manager()


def git(*args, cwd=None):
    who = {f"GIT_{x}_{y}": z for x in ("AUTHOR", "COMMITTER") for y, z in (("NAME", "Nobody"), ("EMAIL", "nobody@invalid"))}
    subprocess.run(["git", *map(str, args)], cwd=cwd, check=True, capture_output=True, timeout=PATIENCE,
                   env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", **who})


def repository(path):
    path = repos / path
    path.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", path)
    (path / "file").write_text("synthetic\n")
    git("add", "file", cwd=path)
    git("commit", "-q", "-m", "Synthetic", cwd=path)
    return path


numbers = iter(range(1000))


def new_map(projects=(), text=None):
    path = maps / f"map-{next(numbers)}" / "projects.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "projects": dict(projects)}) if text is None else text)
    return path


def launch(path, checkout, **env):
    return subprocess.Popen([installed / "rkb-provision", "--map", str(path), "--checkout", str(checkout)], env=ENV | env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def end(p, code=0, why="", patience=PATIENCE):
    out, err = p.communicate(timeout=patience)
    assert p.returncode == code and why in err and out == "", (p.returncode, out, err, why)
    return err


def provision(path, checkout, code=0, why="", **env):
    return end(launch(path, checkout, **env), code, why)


def projects(path):
    whole = json.loads(path.read_text())
    assert whole["version"] == 1 and set(whole) == {"version", "projects"} and path.stat().st_mode & 0o777 == 0o600
    return whole["projects"]


def tree(*roots):
    """Everything there, with its identity, times and content."""
    found = {}
    for root in roots:
        for p in (root, *root.rglob("*")) if os.path.lexists(root) else ():
            m = p.lstat()
            found[p] = m.st_ino, m.st_mode, m.st_mtime_ns, p.read_bytes() if p.is_file() else None
    return found


def untouched(path, checkout, why, **env):
    """A refusal that changes nothing at all, and starts nothing."""
    before, calls = tree(home, maps, repos, run), [c for c in manager.calls if c[0] != "show"]
    provision(path, checkout, 1, why, **env)
    assert tree(home, maps, repos, run) == before, why
    assert [c for c in manager.calls if c[0] != "show"] == calls, why


def cli(name, *args):
    """Run rkb on the store of a stopped service."""
    fd = os.open(stores / name, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = subprocess.run([installed / "rkb", "--store", stores / name, *args], env={}, capture_output=True, timeout=PATIENCE)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)
    finally:
        os.close(fd)


def agent(endpoint, slug, *requests, write=True):
    """The results of one rkb-mcp, the first of them from its handshake. None if it serves nothing."""
    lines = [dict(jsonrpc="2.0", id=i, method=m, params=p) for i, (m, p) in enumerate((("initialize", {}), *requests))]
    p = subprocess.run([sys.executable, "-I", "-S", "-B", installed / "rkb-mcp", "--socket", endpoint, "--project", slug,
                        *(["--allow-write"] if write else [])], env={}, input="".join(json.dumps(x) + "\n" for x in lines),
                       capture_output=True, text=True, timeout=PATIENCE)
    return None if p.returncode else [json.loads(x)["result"] for x in p.stdout.splitlines()]


def note(title):
    return "tools/call", dict(name="rkb_write", arguments=dict(
        request_id="id-" + title, record=dict(kind="note", title=title, text="Synthetic")))


def serves(path, checkout, name):
    """The map gives this checkout alone a new library of this name, which is up, enabled and can be used."""
    entry = projects(path)[name]
    endpoint = str(run / f"rkb-{name}" / "queue.sock")
    assert entry == {"checkouts": [str(checkout)], "socket": endpoint}, entry
    assert manager.active(name) and name in manager.enabled
    for write, scope in (False, {"version": 1, "project": name}), (True, {"version": 2, "project": name, "access": "write"}):
        (hello,) = agent(endpoint, name, write=write)
        assert hello["capabilities"] == {"tools": {}, "experimental": {"rkb/project-scope": scope}}


def withdrawn(name, clean=True):
    """The service of a failed setup is down and disabled, and its library is kept, sound and empty."""
    assert not manager.active(name) and name not in manager.enabled and not (run / f"rkb-{name}").exists()
    assert Path(f"{stores / name}.unclean").exists() != clean and (configs / f"{name}.json").exists()
    assert cli(name, "doctor")[0]["records"] == 0


# A new library.
alpha = repository("Alpha Site")
trap = w / "trap"
trap.write_text(f"#!/bin/sh\ntouch {w}/sprung\n")
trap.chmod(0o700)
for key in ("core.fsmonitor", "core.pager", "core.sshCommand", "alias.rev-parse"):
    git("config", key, ("!" if key.startswith("alias") else "") + str(trap), cwd=alpha)
(alpha / ".rkb.json").write_text('{"project": "stolen", "socket": "/stolen"}')
alpha.chmod(0o775)  # as with a umask of 002
others = {"direct": [str(repos / "gone")], "queued_1": {"checkouts": [str(repository("q1")), str(repository("q2"))],
                                                        "socket": "/run/queued/queue.sock"}}
main = new_map(others)
before = tree(alpha)
provision(main, alpha)
assert tree(alpha) == before and not (w / "sprung").exists()
serves(main, alpha, "alpha-site")
assert list(projects(main)) == [*others, "alpha-site"] and {k: projects(main)[k] for k in others} == others
assert [p.name for p in main.parent.iterdir()] == ["projects.json"]
config = json.loads((configs / "alpha-site.json").read_text())
assert (config["project"], config["after_reboot"], "inbox" in config) == ("alpha-site", "stop", False)
assert all(p.stat().st_mode & 0o077 == 0 for p in (configs / "alpha-site.json", *stores.rglob("*")))
manager.stop("alpha-site")
assert cli("alpha-site", "projects") == [{"project": "alpha-site", "title": "alpha-site"}]
assert cli("alpha-site", "stats") == [] and cli("alpha-site", "doctor")[0]["records"] == 0
manager.start("alpha-site")
endpoint = projects(main)["alpha-site"]["socket"]
_, written = agent(endpoint, "alpha-site", note("one"))
assert "isError" not in written
_, found = agent(endpoint, "alpha-site", ("tools/call", dict(
    name="rkb_search", arguments=dict(project="alpha-site", phrase="one"))), write=False)
assert [x["title"] for x in json.loads(found["content"][0]["text"])] == ["one"]
assert agent(endpoint, "direct") is None
passed("new library: empty, private, up at login, read and write, repository unchanged and nothing of it run")

# What is mapped is left alone, whatever its state.
manager.stop("alpha-site")
before, calls = tree(home, maps, repos, run), len(manager.calls)
for checkout in (alpha, repos / "q2"):
    provision(main, checkout)
direct = new_map({"direct": [str(alpha)]})
before |= tree(maps)
provision(direct, alpha)
assert tree(home, maps, repos, run) == before and len(manager.calls) == calls
manager.start("alpha-site")
passed("retry, and existing direct and queued entries: no change, also with the service down")

# Several callers at once.
racers = [launch(main, checkout) for checkout in [repository("beta")] * 4 + [repository("x/same"), repository("y/same")]]
for p in racers:
    end(p)
found = projects(main)
assert len(found) == 6 and {k: found[k] for k in others} == others
serves(main, repos / "beta", "beta")
first, second = (found[k]["checkouts"] for k in ("same", "same-2"))
assert {*first, *second} == {str(repos / "x/same"), str(repos / "y/same")}
for name in ("same", "same-2"):
    serves(main, *found[name]["checkouts"], name)
agent(found["same"]["socket"], "same", note("private"))
_, listed = agent(found["same-2"]["socket"], "same-2", ("tools/call", dict(name="rkb_list", arguments=dict(project="same-2"))))
assert json.loads(listed["content"][0]["text"]) == []
assert agent(found["same-2"]["socket"], "same") is None
assert sorted(p.name for p in configs.iterdir()) == ["alpha-site.json", "beta.json", "same-2.json", "same.json"]
passed("callers at once: one library for one checkout, separate ones for others with the same name, no lost entry")

# A name that anything has is not used.
gamma = repository("gamma")
(configs / "gamma-2.json").write_text("{}")
(stores / "gamma-3").mkdir()
(stores / "gamma-4.crash-1").mkdir()
(run / "rkb-gamma-5").mkdir()
manager.enabled.add("gamma-6")
manager.failed.add("gamma-7")
# Two sockets of services that are down, one of them named through a link that leads nowhere yet.
(w / "alias.sock").symlink_to(run / "rkb-gamma-9" / "queue.sock")
others = {"gamma": [str(repos / "gone")],
          **{f"other-{i}": {"checkouts": [str(repos / f"gone-{i}")], "socket": str(x)}
             for i, x in enumerate((run / "rkb-gamma-8" / "queue.sock", w / "alias.sock"))}}
taken = new_map(others)
before = {p: x for p, x in tree(configs, stores / "gamma-3", stores / "gamma-4.crash-1", run / "rkb-gamma-5").items() if p != configs}
provision(taken, gamma)
serves(taken, gamma, "gamma-10")
assert before.items() <= tree(home, run).items() and others.items() <= projects(taken).items()
passed("names taken by the map, its sockets, a configuration, a store, its copies, a socket directory or a unit")

# Every name fits Cadre.
for folder, name in ("___", "repository"), ("2026-research", "repo-2026-research"), ("9" * 80, "repo-" + "9" * 40), ("É_x", "x"):
    odd = repository(folder)
    provision(taken, odd)
    serves(taken, odd, name)
    assert re.fullmatch("[a-z][a-z0-9_-]{0,63}", name)
passed("names from digits, long, foreign or no letters")

# What Cadre accepts besides is kept. Entries without a checkout still have their name and socket.
kept = {"comment": "é \u2028", "version": 1, "projects": {
    "epsilon": [], "other": {"checkouts": [], "socket": str(run / "rkb-epsilon-2" / "queue.sock")}},
    "more": {"list": [None, True, 1.5, 10**30, {}], "projects": {}}}
rich = new_map(text=json.dumps(kept))
epsilon = repository("epsilon")
provision(rich, epsilon)
whole = json.loads(rich.read_text())
assert list(whole) == list(kept)
endpoint = whole["projects"]["epsilon-3"]["socket"]
kept["projects"]["epsilon-3"] = {"checkouts": [str(epsilon)], "socket": str(run / "rkb-epsilon-3" / "queue.sock")}
assert whole == kept and agent(endpoint, "epsilon-3") and "epsilon-3" in manager.enabled
passed("other fields of the map and entries without a checkout: kept, their names and sockets not used")

# Maps.
delta = repository("delta")
linked = repos / "linked"
git("worktree", "add", "-q", linked, cwd=delta)
(repos / "alias").symlink_to(delta)
good, gone = str(repos / "q1"), str(repos / "gone")
for why, text in (
    ("", ""), ("", "[]"), ("", '{"version": 1, "projects": {'), ("", "[" * 100000), ("", '{"version": 1, "projects": {}} x'),
    *(("not a version 1", json.dumps(x)) for x in (
        [], {}, {"version": 1}, {"version": 2, "projects": {}}, {"version": True, "projects": {}},
        {"version": 1.0, "projects": {}}, {"version": 1, "projects": []})),
    *(("", f'{{"version": 1, "projects": {{"a": ["{good}"]}}, "more": [{x}]}}') for x in (
        "NaN", "Infinity", "-Infinity", "1e999", '"\\ud800"', '{"a": 1, "a": 2}')),
    ("repeats", '{"version": 1, "version": 1, "projects": {}}'),
    ("repeats", f'{{"version": 1, "projects": {{"a": ["{good}"], "a": ["{gone}"]}}}}'),
    ("repeats", f'{{"version": 1, "projects": {{"a": {{"checkouts": ["{good}"], "socket": "/a", "socket": "/b"}}}}}}'),
    *(("malformed map entry", json.dumps({"version": 1, "projects": {"a": x}})) for x in (
        None, good, [1], [None], ["relative"], [good + "/"], [good + "/../q1"], ["/" + good], [good + "\n"], [good, ""],
        {}, {"checkouts": [good]}, {"checkouts": good, "socket": "/s"}, {"checkouts": [], "socket": "s"},
        {"checkouts": [good], "socket": "s"}, {"checkouts": [good], "socket": None},
        {"checkouts": [good], "socket": "/s", "write": True}, {"checkouts": [], "socket": "/s", "write": True})),
    *(("name that Cadre refuses", json.dumps({"version": 1, "projects": {x: y}}))
      for x in ("", " ", "a\n", "a" * 65, "2026", "A", "é", "-a", "a.b") for y in ([good], {"checkouts": [good], "socket": "/s"})),
    *(("twice", json.dumps({"version": 1, "projects": x})) for x in (
        {"a": [good, good]}, {"a": [good], "b": [good]}, {"a": [gone], "b": {"checkouts": [gone], "socket": "/s"}},
        {"a": [str(delta)], "b": [str(delta)]})),
    ("linked root", json.dumps({"version": 1, "projects": {"a": [str(repos / "alias")]}})),
    ("linked or not", json.dumps({"version": 1, "projects": {"a": [str(linked)]}})),
):
    untouched(new_map(text=text), delta, why)
    untouched(new_map(text=text), good, why)
passed("malformed, duplicate, ambiguous and linked maps")

empty = new_map()
untouched(maps / "absent.json", delta, "No such file")
untouched(os.path.relpath(empty), delta, "not a canonical")
for mode in (0o640, 0o602):
    empty.chmod(mode)
    untouched(empty, delta, "wrong type, owner or mode")
empty.chmod(0o600)
for mode in (0o770, 0o707):
    empty.parent.chmod(mode)
    untouched(empty, delta, "others could change")
empty.parent.chmod(0o700)
(w / "link.json").symlink_to(empty)
untouched(w / "link.json", delta, "not a canonical")
os.link(empty, w / "hard.json")
untouched(empty, delta, "another name")
(w / "hard.json").unlink()
os.mkfifo(maps / "pipe")
untouched(maps / "pipe", delta, "wrong type")
(maps / "pipe").unlink()
passed("unsafe map files")

# Checkouts.
(delta / "sub").mkdir()
bare = repos / "bare"
git("init", "-q", "--bare", bare)
plain_folder = repos / "folder"
plain_folder.mkdir()
fake = repos / "fake"
(fake / ".git").mkdir(parents=True)
moved, spoofed, link = repository("moved"), repository("spoofed"), repository("link")
git("config", "core.worktree", delta, cwd=moved)
(spoofed / ".git/commondir").write_text(f"{delta}/.git\n")
(link / ".git").rename(repos / "elsewhere.git")
(link / ".git").symlink_to(repos / "elsewhere.git")
opened = repository("opened")
opened.chmod(0o707)
bared = repository("bared")
git("config", "core.bare", "true", cwd=bared)
for checkout, why in ((linked, "linked or not"), (repos / "alias", "canonical"), (delta / "sub", "no .git"),
                      (bare, "no .git"), (plain_folder, "no .git"), (fake, "git failed"), (moved, "not the root"),
                      (spoofed, ""), (link, "linked or not"), (opened, "others could change"), (bared, ""),
                      (f"{delta}/", "canonical"), ("delta", "canonical"), ("", "canonical"), (repos / "none", "No such file"),
                      (delta / "file", "")):
    untouched(empty, checkout, why)
for arguments in ([], ["--map", str(empty)], ["--checkout", str(delta), "--map", str(empty)],
                  ["--map", str(empty), "--checkout", str(delta), "more"]):
    p = subprocess.run([installed / "rkb-provision", *arguments], env=ENV, capture_output=True, text=True)
    assert p.returncode == 1 and "usage" in p.stderr
passed("linked, spoofed, nested, bare and open checkouts, and arguments")

# Where the library would be.
for folder in (configs, stores, run):
    folder.chmod(0o750)
    untouched(empty, delta, "wrong type, owner or mode")
    folder.chmod(0o700)
    folder.rename(w / "aside")
    untouched(empty, delta, "No such file")
    folder.symlink_to(w / "aside")
    untouched(empty, delta, "not a canonical")
    folder.unlink()
    (w / "aside").rename(folder)
(installed / "rkb").chmod(0o770)
untouched(empty, delta, "wrong type, owner or mode")
(installed / "rkb").chmod(0o700)
git("init", "-q", home)
untouched(empty, home, "inside the checkout")
shutil.rmtree(home / ".git")
git("init", "-q", maps)
untouched(empty, maps, "inside the checkout")
shutil.rmtree(maps / ".git")
manager.loaded = "not-found"
untouched(empty, delta, "not installed")
manager.loaded = "loaded"
manager.hooks["show"] = lambda name: 1
untouched(empty, delta, "systemctl failed")
manager.hooks.clear()
passed("unsafe or missing destinations and programs, no unit and no manager")


# Failures once the library is made. The next try gets another one.
@contextlib.contextmanager
def replaced(name, text):
    (installed / name).rename(w / "original")
    (installed / name).write_text(text)
    (installed / name).chmod(0o700)
    yield
    (w / "original").replace(installed / name)


tries = 0


def fails(why, clean=True):
    """The setup fails, withdraws its service and leaves the map as it was."""
    global tries
    tries += 1
    name = "delta" if tries == 1 else f"delta-{tries}"
    before = empty.read_text()
    err = provision(empty, delta, 1, why)
    assert empty.read_text() == before and "stopped and disabled" in err, err
    assert [p.name for p in empty.parent.iterdir()] == [empty.name]
    withdrawn(name, clean)


with replaced("rkb-queue", "#!/bin/sh\nexit 1\n"):
    fails("systemctl failed", clean=False)  # for rkb-start this is a crash
for scope in ({"version": 1, "project": "delta"}, None):
    answer = json.dumps({"result": {"capabilities": {"tools": {}, "experimental": {"rkb/project-scope": scope}}}})
    with replaced("rkb-mcp", f"print({answer!r})\n"):
        fails("does not confirm its scope")
with replaced("rkb-mcp", "raise SystemExit(1)\n"):
    fails("python3")
manager.hooks["enable"] = lambda name: 1
fails("systemctl failed")
manager.hooks["enable"] = lambda name: manager.enable(name) or 1
fails("systemctl failed")
manager.hooks["enable"] = lambda name: manager.enable(name) or manager.stop(name)
fails("did not stay up")
manager.hooks.clear()
passed("failed start, handshake or enabling: withdrawn, library kept, map unchanged")

# Failures of the publication, and what changes meanwhile.
manager.hooks["enable"] = lambda name: empty.parent.chmod(0o500)
tries += 1
err = provision(empty, delta, 1, "Permission denied")
empty.parent.chmod(0o700)
withdrawn(f"delta-{tries}")
assert "stopped and disabled" in err and projects(empty) == {}


def edits(change, why):
    """Someone changes something without the lock, just before the publication."""
    global tries
    tries += 1
    manager.hooks["enable"] = lambda name: change()
    provision(empty, delta, 1, why)
    manager.hooks.clear()
    withdrawn(f"delta-{tries}")
    assert [p.name for p in empty.parent.iterdir()] in ([empty.name], [])


theirs = json.dumps({"version": 1, "projects": {"theirs": [good]}})
edits(lambda: empty.write_text(theirs) and None, "the map changed")
assert empty.read_text() == theirs
edits(lambda: (maps / "next").write_text(theirs) and (maps / "next").replace(empty) and None, "the map changed")
assert empty.read_text() == theirs
edits(empty.unlink, "No such file")
assert not empty.exists()
empty.write_text(theirs)


def swap():
    delta.rename(repos / "delta-before")
    shutil.copytree(repos / "delta-before", delta)


edits(swap, "the checkout changed")
(repos / "delta-before").rename(w / "delta-before")
empty.write_text(json.dumps({"version": 1, "projects": {"theirs": [gone]}}))
edits(lambda: Path(gone).symlink_to(delta), "linked root")
Path(gone).unlink()
edits(lambda: Path(gone).mkdir(), "mapped checkout or socket changed")
Path(gone).rmdir()
empty.write_text(theirs)

# A file of someone else in place of the new map is neither published nor removed.
source = (installed / "rkb-provision").read_text()
for before, after, why in (
        ('        new = start.create(', '        open(fresh, "x").write("not ours")\n        new = start.create(', "File exists"),
        ('        start.same(fresh, new)', '        os.unlink(fresh)\n        open(fresh, "x").write("not ours")\n'
         '        start.same(fresh, new)', "file was replaced")):
    assert source.count(before) == 1
    with replaced("rkb-provision", source.replace(before, after)):
        tries += 1
        provision(empty, delta, 1, why)
    withdrawn(f"delta-{tries}")
    (strange,) = set(empty.parent.iterdir()) - {empty}
    assert strange.read_text() == "not ours" and empty.read_text() == theirs
    strange.unlink()
passed("failed publication and changed map, checkouts or new file: withdrawn, others' changes kept")

# Signals. Setup hangs in the start, as a slow manager would let it.
reached, release = threading.Event(), threading.Event()


def hang(name):
    manager.start(name)
    reached.set()
    release.wait(PATIENCE)


manager.hooks["start"] = hang
p = launch(empty, delta)
assert reached.wait(PATIENCE)
p.terminate()
end(p, 1, "interrupted")
release.set()
tries += 1
withdrawn(f"delta-{tries}")
assert empty.read_text() == theirs

# Killed with the service enabled and nothing published. It stays, and the next try neither uses nor changes it.
reached.clear()
release.clear()
manager.hooks = {"enable": lambda name: manager.enable(name) or reached.set() or release.wait(PATIENCE) and None}
p = launch(empty, delta)
assert reached.wait(PATIENCE)
p.kill()
end(p, -signal.SIGKILL)
release.set()
manager.hooks.clear()
tries += 1
orphan = f"delta-{tries}"
assert manager.active(orphan) and orphan in manager.enabled and empty.read_text() == theirs
before = (configs / f"{orphan}.json").read_text()
provision(empty, delta)
serves(empty, delta, f"delta-{tries + 1}")
assert projects(empty)["theirs"] == [good] and orphan not in projects(empty)
assert manager.active(orphan) and (configs / f"{orphan}.json").read_text() == before
passed("interrupted: withdrawn. Killed: the orphan is not published or reused, and a retry succeeds")

# The manager answers nothing any more. Another caller gives up its turn, and both end well before Cadre's 90 seconds.
stuck = new_map()
reached.clear()
release.clear()
manager.hooks = {verb: lambda name: release.wait(2 * PATIENCE) and None for verb in ("disable", "stop")}
manager.hooks["start"] = lambda name: reached.set() or release.wait(2 * PATIENCE) and 1
manager.hooks["show"] = lambda name: release.wait(2 * PATIENCE) and None if reached.is_set() else None
began = time.monotonic()
p = launch(stuck, delta)
assert reached.wait(PATIENCE)
provision(stuck, repos / "beta", 1, "another setup is still running")
waited = time.monotonic() - began
assert "PERHAPS STILL RUNNING OR ENABLED" in end(p, 1, "timed out", patience=85)
took = time.monotonic() - began
assert waited < 30 and took < 80 and projects(stuck) == {}, (waited, took)
release.set()
manager.hooks.clear()
passed(f"a frozen manager: the waiting caller ended after {waited:.0f} seconds, the setup after {took:.0f}")

# There is an end to the names.
last = repository("last")
for i in range(1, 21):
    (stores / ("last" if i == 1 else f"last-{i}")).mkdir()
untouched(empty, last, "twenty libraries")
passed("no endless series of remains")

for name in list(manager.running):
    manager.stop(name)
assert not list(run.glob("rkb-*/queue.sock"))
print(done, "groups passed")
scratch.cleanup()
