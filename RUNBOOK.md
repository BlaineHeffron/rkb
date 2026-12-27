# Everyday use and recovery

How one person runs RKB for cooperating local agents: one store and one foreground `rkb-queue` for each research
domain. `rkb-queue` is still a [prototype](README.md#prototype-a-local-queue). The [rehearsal](#rehearse) uses synthetic
data only, and passing it does not approve real records.

**Before you begin,** `rkb`, `rkb-queue`, `rkb-archive` and `rkb-mcp` must be on your `PATH` in every terminal. After
`cargo build --release --locked --offline`, this is enough in the source directory, without installing anything:

```sh
PATH="$PWD/target/release:$PWD/tools:$PATH"
```

## The rule

**While a queue runs, it alone uses its store. Everything else waits until it has stopped.** Agents connect only with
`rkb-mcp --socket`. Run `rkb`, `doctor` and backups only while the queue is stopped, and always through `flock -n`,
which takes the same lock as the queue:

```sh
flock -n "$STORE" rkb --store "$STORE" doctor
```

If this prints nothing and exits with status 1, a queue or other maintenance has the store. Do not run the command
without `flock` instead. In the other direction, a queue refuses to start while such a command runs. Check the path
first: `flock` may create an empty file where nothing exists.

| Enforced | Only by cooperation |
| --- | --- |
| One queue for each store | Nobody opens the store directly: `rkb`, `rkb-archive`, `rkb-mcp` without `--socket` and SQLite tools do not look at the lock |
| The queue uses one connection at a time | Maintenance goes through `flock -n`, one command at a time |
| Every start is held, and only the operator's input opens a project | The operator checks the store before opening |
| An agent with `--socket` never falls back to the store | Every agent is configured with `--socket` |

**Why.** Stores use SQLite's write-ahead log (WAL). SQLite has a [WAL-reset bug](https://sqlite.org/wal.html#the_wal_reset_bug)
that can damage a database when several connections write or checkpoint at the same moment. It is fixed in 3.51.3 and
some backports. A distribution's version number, such as Ubuntu's 3.45.1, does not show whether it has the fix, so
assume that it does not. One connection at a time avoids the condition. A version that seems new enough is no reason to
drop the rule unless the fix is confirmed for the library that is really loaded. These show the version for Python, and
the file that the queue loads:

```sh
python3 -I -c 'import sqlite3; print(sqlite3.sqlite_version)'
ldd "$(command -v rkb-queue)" | grep sqlite
```

## Start and open

Give each domain its own store, socket directory and terminal. Set these in every terminal you use for that domain:

```sh
STORE=/path/to/stores/alpha   # no slash at the end, here and in RUN
RUN=/path/to/run/alpha   # must not exist; its parent must, be yours, and be writable by nobody else
```

The example serves one project, `demo`, for reading. Every project you name must already exist in this store.

1. **Check the store.** Go on only if this prints `"integrity":"ok"`:

   ```sh
   flock -n "$STORE" rkb --store "$STORE" doctor
   ```

2. **Start the queue** in the foreground, in a terminal that stays open. In `tmux` or `screen` it survives a lost connection.

   ```sh
   rkb-queue --store "$STORE" --socket-dir "$RUN" --peer-uid "$(id -u)" --read demo
   ```

   `ready, every project is held` means that it has the lock and could open every named project. Nothing is served yet.
   After any other answer, do not go on.
3. **Note which socket directory this queue made for this store,** from another terminal, after every start. First check
   that `STORE` and `RUN` there are the two in the command you just started. Recovery needs the note:

   ```sh
   NOTE="$STORE.note-$(date +%Y%m%dT%H%M%S)"
   (umask 077; set -C; stat -c '%d %i %u %a %F' -- "$STORE" "$RUN" "$RUN/queue.sock" > "$NOTE") && echo "noted $NOTE"
   ```

   Each start gets a new note. Without `noted`, type `stop`, do not use that note, and find out why.
4. **Type `open demo`** and wait for the answer `open demo`. Do this yourself each time. Do not script it.
5. **Check the whole path that an agent uses.** This must print a line and succeed:

   ```sh
   echo '{"jsonrpc":"2.0","id":1,"method":"initialize"}' |
     rkb-mcp --socket "$RUN/queue.sock" --project demo |
     grep -F '"rkb/project-scope": {"version": 1, "project": "demo"}'
   ```

   While the project is held or the queue is gone, `rkb-mcp` says `project scope unavailable` and nothing matches.
6. **Start the agents,** [configured with `--socket`](README.md#connect-an-agent-to-the-queue).

**To allow writes instead,** use `--write demo` in place of `--read demo` in step 2. It includes reading, and naming the
project twice is refused. In step 5, ask for writing and expect the other scope:

```sh
echo '{"jsonrpc":"2.0","id":1,"method":"initialize"}' |
  rkb-mcp --socket "$RUN/queue.sock" --project demo --allow-write |
  grep -F '"rkb/project-scope": {"version": 2, "project": "demo", "access": "write"}'
```

Only agents started with `--allow-write` can then write. The others still only read.

**Keep the control input alive.** The queue runs until its standard input ends. That input is the terminal you type in.

- Do not start it with `&`, from `cron`, with `</dev/null` or behind `echo ... |`. It would stop at once, or be suspended
  while it keeps the lock.
- Ctrl-D is a clean stop. Ctrl-Z suspends it: agents time out until you type `fg`.
- Ctrl-C, closing the terminal, or `kill` ends it uncleanly. Then [recover](#recover-after-a-crash).

## Hold, stop and restart

- **Hold** when you want agents to pause: `hold SLUG`. Repeat it until it answers `drained SLUG`. Reads then fail, and
  writes report an unknown outcome. `open SLUG` resumes.
- **Stop** before any maintenance, a backup, an upgrade or a shutdown: hold each project until it is drained, then type
  `stop`. Wait for `stopped` and the shell prompt. If a disk stalls this can take long. Ending it by force is a crash.
- **Stop and check** if agents keep failing while the project is open. Whenever the queue ends without `stopped`, for
  example with `service had halted, check the store`, follow [recovery](#recover-after-a-crash).
- **Restart** with the same command. Every project is held again. Agents that are still running reconnect by themselves
  once you open it. An agent whose server exited because the project was held must start that server again.

Other domains have their own queue and are not affected.

## Recover after a crash

Agents must keep each `request_id` and its record until they have the receipt.

**From here to the end of step 4, nobody else does anything:** no start of any queue, no maintenance and no change of
socket directories, for this domain or any other whose socket directory has the same parent. The lock covers only this
store. It says nothing about who owns `$RUN`, which may belong to another store's queue if the path is wrong. Queues
that already run may go on.

1. **Do not start the queue yet, and leave the socket directory.** A start would be refused because of that directory, but
   only after it had opened the store. The directory does not show whether the old queue is gone.
2. **Confirm that no queue is left, and keep the state as it is.** Copy the whole store, with any `store.db-wal`, before
   anything opens it:

   ```sh
   KEEP="$STORE.crash-$(date +%Y%m%dT%H%M%S)"
   flock -n "$STORE" sh -c 'mkdir -m 700 "$2" && cp -a "$1" "$2/store"' sh "$STORE" "$KEEP" && echo copied
   ```

   Without `copied`, stop here. The old queue may still run, perhaps suspended in another terminal: end it there.
   If the queue halted because the store directory was replaced, `$STORE` now names something else. Stop here too, and
   find out what happened to the original before you check or start anything.
3. **Check:** `flock -n "$STORE" rkb --store "$STORE" doctor` must print `"integrity":"ok"`. If not, do not start the
   queue. Keep the store and the copy, and [restore a backup](#back-up-and-restore) elsewhere. Never delete
   `store.db-wal` or `store.db-shm`: the first may hold committed records, and both may also be there after a clean stop.
4. **Move the old socket directory aside.** This holds the lock throughout. It moves the directory only if the note pairs
   it with this store and it holds nothing but its socket, and then checks that it arrived. First check yourself that
   `STORE` and `RUN` belong together, that `NOTE` is the one from this store's last start, and that no other queue was
   started with this `RUN`:

   ```sh
   NOTE=/path/to/stores/alpha.note-TIME   # as printed at the last start
   STALE="$RUN.stale-$(date +%Y%m%dT%H%M%S)"
   flock -n "$STORE" sh -c '
     store=$1 run=$2 note=$3 stale=$4
     gone() { [ ! -e "$1" ] && [ ! -L "$1" ]; }
     noted() {
       now=$(stat -c "%d %i %u %a %F" -- "$store" "$1" "$1/queue.sock") && old=$(cat -- "$note") && [ "$now" = "$old" ]
     }
     [ -d "${run%/*}" ] && [ -x "${run%/*}" ] || exit 1
     if gone "$run"; then echo absent; exit 0; fi
     noted "$run" && [ "$(ls -A -- "$run")" = queue.sock ] && gone "$stale" || exit 1
     mv -T -n -- "$run" "$stale" && gone "$run" && noted "$stale" && echo moved
   ' sh "$STORE" "$RUN" "$NOTE" "$STALE"
   ```

   Go on only after `moved`, or after `absent` if you have checked that `$RUN` is the right path. Otherwise something is
   uncertain: a link, another store's or a replaced directory, extra files, or no note from the last start. Delete and move nothing. Find out
   what it is, or leave it there and use a new path for `RUN`, also in the configuration of the agents.
5. **Start and open** [as usual](#start-and-open).
6. **Settle uncertain writes.** The agent sends the same `request_id` with the same `record` again. If the write had been
   stored, it gets the original receipt and nothing is added. Otherwise it is stored now, once. A new ID would add a
   second record, and the same ID with another record is refused. Nothing is replayed automatically. If the ID or the
   record is lost, search the project and decide by reading.

## Back up and restore

Back up each domain separately, with its queue stopped. Every destination must be new:

```sh
flock -n "$STORE" rkb-archive backup "$STORE" /path/to/backups/alpha-1
rkb-archive restore /path/to/backups/alpha-1 /path/to/stores/alpha-restored
flock -n /path/to/stores/alpha-restored rkb --store /path/to/stores/alpha-restored doctor
```

To use a restored store, stop the old queue and start one with the new `--store`. Keep the old store. From the first
write on, the two differ.

**A backup knows only the receipts it was made with.** Settle uncertain writes in the current store before you switch to
a restored one. In an older copy, a retry of a later write is not recognized: it is stored as a new record with another
UID. If the current store is lost, search the restored one and decide by reading, instead of sending old requests again.

## Upgrade and go back

No release so far has changed the schema, including the one that added [PDFs and bibliography](README.md#pdfs-and-bibliography).

1. Stop the queue, [back up](#back-up-and-restore), and keep the old programs.
2. Replace `rkb`, `rkb-queue` and all the tools together. An older queue refuses the new requests, which agents then see
   as failed or unknown.
3. Run `doctor`. It now also reads every document. `document missing or damaged` means that a file in `documents` is not
   what the store lists, perhaps since long before the upgrade.
4. Start and open as usual, and make an [inbox](README.md#from-a-pdf-to-a-citation) for each project that needs one.

An entry that an earlier version stored in a form that is now refused stays readable. `rkb_export` lists it under
`skipped` if it cannot be exported. Give it a whole new entry with `rkb_cite`.

To go back, stop the queue and use the old programs with the same store. Entries and attachments then are ordinary works
and notes. With those programs, do not revise them: they do not apply the rules for entries.

**If `doctor` reports a document,** the records are not affected. Do not start the queue. Find the damaged file: its
name is its SHA-256 digest.

```sh
(cd "$STORE/documents" && for f in *; do echo "$f  $f"; done | sha256sum --quiet -c)
```

A missing file is not shown there, but a backup stops at it and names it. Take that file from the `documents` of a backup,
or from the original PDF, whose digest must be the same. Copy it to `$STORE/documents/DIGEST`, and run `doctor` again.

**After an interrupted attachment** nothing needs repair. The agent sends the same request again. A file `part-...` or
one that no record lists may stay in `documents`. It does no harm.

## Rehearse

```sh
python3 -I -B tests/rollout_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
```

This runs the steps above on disposable stores with the real queue, MCP server and archive tool. It takes the lock with
the same system call as `flock`, and does the copy and the checked move in Python. Not rehearsed: the shell commands for
these, `stat` and `grep`, terminal signals, power loss, a full or failing disk during service, a queue suspended or
stalled for long, the WAL-reset bug itself, and long use.
