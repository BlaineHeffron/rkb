# RKB

RKB is a small local research store for people and agents. It keeps works, passages, claims and checks as
immutable revisions, links each claim to the exact revision it rests on, and shows when that evidence has since
changed. Everything lives in one SQLite database on your machine. The software makes no network connections.

## Set up

You need Linux, Rust, Python 3.11 or newer for the three tools, and SQLite with FTS5 (library and
development files). Use SQLite 3.45.1 or newer for both Rust and Python; older versions are untested and may check less.
Testing uses Linux, Rust 1.98 and Python 3.12. There are no other dependencies.

```sh
cargo build --release --locked --offline
python3 -I -B tests/check.py "$PWD/target/release/rkb"
python3 -I -B tests/split_check.py "$PWD/target/release/rkb"
```

The tests use only synthetic data in temporary directories. To install, copy `target/release/rkb`,
`tools/rkb-archive`, `tools/rkb-split` and `tools/rkb-mcp` into the same directory on your `PATH`. The MCP server runs
the `rkb` that sits beside it, and `rkb-split` uses both `rkb` and `rkb-archive` there.

The store is `~/.local/share/rkb` unless `RKB_HOME` or `--store DIR` names another directory. `rkb init` creates
that directory, readable only by you. Its parent must exist and the directory itself must not.

## Use

```text
rkb [--store DIR] [--project SLUG [--allow-write]] COMMAND
  init | projects | stats | doctor
  search PROJECT PHRASE [KIND|-] [LIMIT] [OFFSET]
  list PROJECT KIND|- [LIMIT] [OFFSET]
  show UID [REVISION] | history UID | links UID [LIMIT] [OFFSET]
  write REQUEST_ID  (one JSON object on standard input)
--project limits any command except init, doctor and write to one existing project
--allow-write also permits write there, without a project field; otherwise it only goes with projects
```

Every command prints a JSON array. An unknown UID or `PROJECT` argument gives an empty array, but an unknown
`--project SLUG` is an error. Errors go to standard error with exit status 1. Search matches a literal phrase in the
current revisions of one project.

Write a work, then a passage quoting it:

```sh
rkb init
echo '{"project":"demo","kind":"work","title":"Sample report","text":"A synthetic abstract."}' | rkb write demo-1
# [{"uid":"<work uid>","revision":1}]
echo '{"project":"demo","kind":"passage","title":"Main result","text":"The quoted sentence.",
  "body":{"locator":"p. 3"},
  "pins":[{"rel":"quotes","uid":"<work uid>","revision":1}]}' | rkb write demo-2
```

| Field | Meaning |
| --- | --- |
| `project` | 1 to 100 characters. A new name creates a new project, so check the spelling. |
| `kind` | `work`, `question`, `note`, `passage`, `claim`, `check`, `handoff` or `attempt` |
| `title`, `text` | Required, not blank |
| `body` | Optional JSON object for structured details |
| `pins` | Optional links to other records in the same project, each exactly `rel`, `uid` and `revision` |
| `uid`, `expected` | Both required to revise a record: its UID and the revision you read |

In `body`, write exact decimal measurements and their uncertainties as strings, such as `"mass": "1.2300"` and
`"uncertainty": "0.0010"`. A fractional JSON number may be rounded, become zero if it is very small, or lose significant
trailing zeros.

A pin must name the current revision of its target. Its `rel` is one of:

- `context`: any record to any record.
- `quotes`: a passage to a work. A passage needs exactly one, and text in `body.locator`.
- `basis`: a claim to a work, passage or claim. A claim needs at least one.
- `checks`: a check to a claim, passage or work. A check needs exactly one, and a `body.outcome` of `pass`, `fail`
  or `cannot_assess`.

**Revising.** A write with `uid` and `expected` adds a revision and keeps the old ones. If someone else revised the
record first, it fails with `CONFLICT`: read the record again before retrying. Pins belong to one revision, so repeat
those that still apply.

**Retrying.** Choose a new request ID for each intended write. Sending the same ID with the same input returns the
original result and writes nothing. The same ID with different input is refused. Input is compared byte for byte,
ignoring only surrounding whitespace. IDs are shared by all writes made without `--project`. Writes made with
`--project SLUG --allow-write` have separate IDs for each project, limited to 1 to 128 ASCII letters, digits, `.`, `_`,
`:` or `-`. Switching between the two is not a safe retry, even within one project: it adds a second record. Request IDs
appear in the system's process list, so keep them opaque and free of anything sensitive.

**Stale links.** `links` shows a record's current outgoing pins and all incoming ones. `own_revision` is the pinned
revision of the record you asked about and `revision` is that of the other record. `stale` is 1 when either has a
newer revision and 0 otherwise. Staleness is reported, never repaired for you.

## Back up and restore

```sh
rkb doctor
rkb-archive backup ~/.local/share/rkb /path/to/new-backup
rkb-archive restore /path/to/new-backup /path/to/new-store
rkb --store /path/to/new-store doctor
```

A backup can run while the store is in use, but not safely with every SQLite: unless yours is known to have the fix for
the [WAL-reset bug](RUNBOOK.md#the-rule), make it only while nothing else has the store open. Both commands need a
destination that does not exist, check the database and the checksum of every document it lists, and put the result in
place only when complete. They refuse damaged, missing or linked files, and never replace anything, even an empty
directory that appears during the run. Do not copy a live `store.db` by hand, because recent writes may still be in its
journal.

Putting the result in place uses Linux's `renameat2` with `RENAME_NOREPLACE`. This needs kernel 3.15 or newer, a C
library that provides it, such as glibc 2.28 or newer, and support in the destination's filesystem, which some network
filesystems lack. Without it, both commands stop with an error and leave nothing behind.

`doctor` checks the database, its search index, revision sequences and project boundaries. It does not read document
files; a backup does. If a run is killed, a `tmp*` directory holding a partial copy may remain beside the destination.
If `init` is interrupted, remove the new directory before trying again.

## Split into one store per project

`rkb-split` turns a snapshot of one library into a new directory with one independent store for each project, named
after it. It has been tested with synthetic data only.

1. Stop everything that uses the library, including agents and `rkb-queue`, and keep it stopped. Later writes would be
   missing from the result.
2. Make the snapshot, as a separate step. `rkb-split` reads only that snapshot. It never opens a live store or makes a
   backup, and it refuses a store directory.
3. Split it into a directory that does not exist yet, outside the snapshot, then check the result.

```sh
rkb --store /path/to/library doctor
rkb-archive backup /path/to/library /path/to/snapshot
rkb-split /path/to/snapshot /path/to/new-stores
rkb --store /path/to/new-stores/SLUG doctor
```

**What is kept.** Each store has its project's title, records with their UIDs, every revision and time, links with
their exact pins and details, import data, request receipts and documents. A document that several projects cite is
copied into each of their stores. References in `body`, such as URLs or paths, are kept as text and never followed. A
project without records becomes an empty store. The search index is built anew from the project's own records.

**What is refused.** The command stops with one line on standard error and exit status 1, without putting anything at
the destination, if anything is in doubt:

- The snapshot has a journal, a link, or a missing, extra or changed file, or fails `doctor`.
- A revision written by `rkb` does not have exactly one receipt that matches its project, content and pins, or a
  document belongs to no record.
- A project name is not 1 to 100 ASCII letters, digits, `.`, `_` or `-`, starts with `.` or `-`, or differs from
  another only in case. RKB cannot rename a project.

Before anything appears at the destination, every store is compared with the snapshot row by row and passes `doctor`,
and together they must hold all of it. The complete set is then put in place in one step, under the same conditions as
[a restore](#back-up-and-restore), and the number of rows in each store is printed. The snapshot is not changed, apart
from access times. The run needs free space beside the destination for a second copy of the snapshot as well as the new
stores.

**After a failure.** Exit status 3 means that the complete, checked result is in place, but that a later step failed:
flushing its directory to disk, removing the temporary copies, or printing the counts. Run `doctor` on each store
before you use it, or remove the new directory and split again. A killed or interrupted run can leave a private `tmp*`
directory with partial copies beside the destination. Remove it. If the destination exists after such a run, it is
complete, but treat it as after status 3. Keep the library and the snapshot until you have checked the new stores.

**Afterwards the stores know nothing of each other.**

- Send a retry to the store of the same project, in the same way as the first time, with or without `--project`. It
  then returns the original result, even if the record has been revised since.
- Another store does not recognize it. Without `--project`, a write that names another project creates that project
  there, with a second copy of the record.
- Request IDs used without `--project` were unique across the library. Now each store has its own, and nothing notices
  when two stores use the same one for different writes.
- Links between stores are not possible. Back up each store separately.

## Agent access

`rkb-mcp` is an optional MCP server over standard input and output. A typical client configuration is:

```json
{
  "mcpServers": {
    "rkb": {
      "command": "/path/to/bin/rkb-mcp",
      "env": {"RKB_HOME": "/path/to/store"}
    }
  }
}
```

It offers `rkb_projects`, `rkb_search`, `rkb_list`, `rkb_show` and `rkb_links`. It has no write tool, unless you
[allow writes](#let-an-agent-write), and accepts no paths or other commands. `rkb_show` returns the current revision
only.

As configured above, the server can read every project. To limit it to one existing project, add
`"args": ["--project", "SLUG"]`. `RKB_HOME` must then be set to an absolute path. Each process serves one scope, which
no request can change. Records of other projects look exactly like missing ones. The server exits with status 1, before
answering anything, if the arguments or `RKB_HOME` are wrong, the project or store is missing, or the `rkb` beside it
cannot enforce the limit.

A launcher that relies on the limit must check for it, because a version without this feature ignores the arguments
and serves everything. Send `initialize` first. Continue only if `capabilities` in the result has this
`rkb/project-scope` value, exactly and with your slug, alongside `tools`:

```json
{"tools": {}, "experimental": {"rkb/project-scope": {"version": 1, "project": "SLUG"}}}
```

The limit covers records and links, not what people wrote: text or `body` that mentions another project is returned as
it is, and no reference inside it is followed. The launcher must also keep the client away from the store files and the
`rkb` command, which are not limited.

The server needs only `PATH`, to find `python3`, and `RKB_HOME`. Without `--allow-write` it never writes
records, but SQLite needs to create `store.db-wal` and `store.db-shm` in the store directory when they are absent.
Without write permission, reads work only while both files exist and are readable. This is tested on Linux with a
read-only directory and read-only files; other systems may differ. If the files are missing, a limited server exits at
startup, and an unlimited one reports that the query failed.

### Let an agent write

To let an agent add and revise records in one existing project, use exactly
`"args": ["--project", "SLUG", "--allow-write"]`. This adds one tool, `rkb_write`, to the five above. It cannot delete,
create projects, attach files or reach another project. The server exits at startup if the store cannot be written or
the `rkb` beside it does not confirm that it supports this. Passing that check does not promise that a later write will
succeed: the disk may fill, or another writer may hold the store. A launcher should require this exact value instead:

```json
{"tools": {}, "experimental": {"rkb/project-scope": {"version": 2, "project": "SLUG", "access": "write"}}}
```

`rkb_write` takes a `request_id` and one `record` with the fields and limits [described above](#use), except `project`,
which is always the server's own. Four calls, each using the `uid` and `revision` returned by the one before, record a
source, a passage in it, a claim and a check:

```json
{"request_id": "report-1", "record": {"kind": "work", "title": "Sample report", "text": "A synthetic abstract.",
  "body": {"source": "Synthetic Press, 2020"}}}
{"request_id": "report-2", "record": {"kind": "passage", "title": "Main result", "text": "The quoted sentence.",
  "body": {"locator": "p. 3"}, "pins": [{"rel": "quotes", "uid": "<work uid>", "revision": 1}]}}
{"request_id": "report-3", "record": {"kind": "claim", "title": "Finding", "text": "What the passage supports.",
  "pins": [{"rel": "basis", "uid": "<passage uid>", "revision": 1}]}}
{"request_id": "report-4", "record": {"kind": "check", "title": "Finding checked", "text": "Compared with p. 3.",
  "body": {"outcome": "pass"}, "pins": [{"rel": "checks", "uid": "<claim uid>", "revision": 1}]}}
```

- **No answer, or "outcome is unknown".** Send the same `request_id` and `record` again. If the first call was stored,
  this returns its original result, even if the record has been revised since. The order of fields does not matter
  here, but do not retry through the `rkb` command, which compares input byte for byte.
- **Revising.** Add `uid` and `expected`, the revision you read, and use a new `request_id`. The new revision replaces
  `title`, `text`, `body` and `pins`, so repeat what still applies.
- **`CONFLICT`.** Nothing was stored. Call `rkb_show`, reconsider the change against the current text, and send it with
  the current revision as `expected`. The message is the same for a missing, imported or other project's record.
- **`invalid or stale pin`.** Nothing was stored. Read the pinned record again and decide whether its current revision
  still supports yours before pinning that.

Anything the agent reads may try to instruct it, and with this option it can act on that by writing permanent records.
Allow it only for a project where you would accept that, and review what it adds.

## Prototype: a local queue

`rkb-queue` is an experiment for local agents that work at the same time. One foreground process takes their reads and
writes over a Unix socket and runs them one after another, by the same rules as `rkb --project`. It is not ready for
real records. `rkb` never uses it, and `rkb-mcp` does only [when told to](#connect-an-agent-to-the-queue).

```sh
rkb-queue --store /path/to/store --socket-dir /path/to/new-dir --peer-uid "$(id -u)" --write SLUG --read OTHER
```

`--write` allows reads and writes in one existing project, and `--read` only reads. Repeat them for up to eight different
projects in all. All others are refused. `--peer-uid` names the only user that may
connect, and must be the one running the service. That user must own the store directory, with mode `0700`, and the
parent of the socket directory, which others may not write to. Keep every directory above both of them stable and under
the control of people you trust, because only the store and that parent are checked. The service creates the socket
directory, with `queue.sock` in it. A second service on the same store is refused.

**Every project starts held, after every start.** Type commands on standard input:

| Command | Effect |
| --- | --- |
| `open SLUG` | Accepts what the project allows. Refused until earlier work has drained |
| `hold SLUG` | Withdraws permission at once. Answers `draining SLUG N`, or `drained SLUG` once nothing is left. Repeat it to ask again |
| `stop`, or end of input | Ends every request that is not yet decided. A commit that has begun is completed and its receipt still sent. Then removes the socket |

If the socket or its directory was replaced, the service leaves everything there in place and reports that it was not
cleaned up. After a kill or crash, including Ctrl-C, the socket directory remains and the next start is refused. Do not
just delete it: [recover](RUNBOOK.md#recover-after-a-crash) first. The [runbook](RUNBOOK.md) has the steps for everyday use.

**Protocol.** One connection carries one request, here a write. Every line ends with a newline and separates its fields with tabs.
`LENGTH` is the size in bytes of the record, which has no terminator of its own:

```text
client:  rkb-queue/1  write  SLUG  REQUEST_ID  LENGTH
service: go
client:  the record, as for --allow-write, and nothing after it
service: STATUS  DETAIL, then closes the connection
```

A read has its own header, and its result has a line of its own. `ACCESS` is `read`, or `write` to be refused unless
the project may be written:

```text
client:  rkb-read/1  ACCESS  SLUG  LENGTH
service: go
client:  the query, of at most 4096 bytes, and nothing after it
service: rows  SIZE, then exactly SIZE bytes: what `rkb` would print. Then closes the connection
```

A query is one of these, with every argument given and a NUL byte between them: `projects`,
`search PROJECT PHRASE KIND|- LIMIT OFFSET`, `list PROJECT KIND|- LIMIT OFFSET`, `show UID` or `links UID LIMIT OFFSET`.
It sees only the project in the header. With `ACCESS` `write`, `projects` also proves that a write could start. In place
of `rows`, the service may answer `refused` or `not_run`, on one line as below.

| Status | Meaning |
| --- | --- |
| `committed`, `replayed` | Stored by this call, or by an earlier one. The detail is `{"uid":...,"revision":...}` |
| `refused` | A rule forbids it. This call stored nothing |
| `not_run` | Busy, held, late, cancelled, stopping or halted. This call stored nothing, but an earlier one may have |
| `unknown` | It may be stored |

- **Any missing or partial reply after the record was sent also means unknown.** Send the same request ID and the same
  bytes again. The service never retries by itself, and its queue is lost when it ends.
- Closing the connection, closing only its sending side, or sending more than `LENGTH` bytes cancels the request if the
  service notices before it decides to commit. Extra bytes that arrive together with the record are always noticed.
  Later ones are looked for while the request waits and once more just before that decision. After it, a disconnect
  cannot undo the commit. The client cannot tell which came first, so the outcome is unknown to it.
- Limits: 16 connections that have not been admitted, and 8 admitted requests per project, each with one record of
  at most 1 MiB or one result of at most 2 MiB. A larger result is refused, so ask for fewer rows. When either is full, a new one gets `not_run busy` without waiting.
- Time limits run from the moment the service accepts the connection: 2 seconds for the header, and 10 for the decision
  to commit or to release a result. The record or query has 2 seconds from `go`, and the client 1 second to take the
  whole reply. A late request gets `not_run` when the service next checks it. SQLite
  itself is not interrupted, so that check can come later than the limit.
- Projects take turns. Within one, requests run in the order in which they were queued, which is after each has
  arrived in full. That can differ from the order of connecting.
- A hold hides results that are not yet released: a write that was already committing becomes `unknown`, without its
  receipt. **A receipt is released at one moment, when the service decides the reply under its lock, just before sending
  it.** A hold after that moment does not take it back. After `drained` the service sends nothing more for the project,
  but bytes that the operating system already holds may still reach the client.
- A result is released at the same kind of moment, and only if the read could still start then. After a hold, a stop or
  the time limit it is `not_run`, without its rows.
- A stop differs from a hold: it ends requests that are not yet decided, but does not withdraw the receipt of a commit.
- If the state of the store is in doubt, or its directory was replaced, the service halts and answers `not_run` to every
  later request. Stop it and follow [recovery](RUNBOOK.md#recover-after-a-crash) before you start it again.

To test it, build first, then use only synthetic data as these do:

```sh
cargo test --lib --locked --offline
python3 -I -B tests/queue_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
python3 -I -B tests/adapter_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
python3 -I -B tests/rollout_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
```

### Connect an agent to the queue

Start `rkb-queue`, open the project, and then start the server with exactly these arguments. Leave out `--allow-write`
for an agent that should only read:

```json
"args": ["--socket", "/path/to/new-dir/queue.sock", "--project", "SLUG", "--allow-write"]
```

The tools, their answers and the `rkb/project-scope` value are the same as without `--socket`, and a launcher should
check that value in the same way. Writes need both `--write SLUG` at the service and `--allow-write` here. Request IDs are
shared with `rkb-mcp --project SLUG --allow-write`, so a write can be retried through either, but use the
direct one only while the queue is stopped, [as maintenance](RUNBOOK.md#the-rule). `RKB_HOME` is not used.

- **Start.** The server exits with status 1, before answering anything, if the service is not running, speaks another
  protocol, or does not allow this access, and also while the project is held.
- **Afterwards** each call makes one new connection and is tried once, for at most 15 seconds. If the project is held or
  the service is gone, a read answers `Local query failed.` and a write says that its outcome is unknown. The server
  keeps running, and works again once the service is back at the same path and the project is open. Then send the same
  `request_id` and `record` again.
- **No fallback.** With `--socket` the server never opens the store or runs `rkb`, whatever fails.
- **Checks.** The socket directory must be a real directory with no access for others. It, the socket and the process that
  listens must belong to the user running the server. An incomplete, malformed or unexpected answer counts as a failure,
  and its content is not shown to the agent.

**What it does not do.** Every process of the same user is trusted. Any of them can read and write every open project
within what the service allows, pose as the service, fill the queue, or bypass it by opening the store directly. The
project scope of one server keeps its own client to one project. It does not isolate agents of the same user. The limits
and holds bind only clients that use the socket. A stalled disk cannot be interrupted, so a reply, a drain or a stop may
then wait without limit.

## Safety and limits

- Projects organize records. They are not access control: anyone who can read the store files, and any agent connected
  without `--project`, can read every project.
- The store and its backups are not encrypted. A backup's checksums reveal damage, not deliberate tampering.
- Stored text is untrusted. Agents should treat it as data, not instructions. A recorded `pass` is somebody's
  judgment, not proof.
- History is permanent. There is no delete command, so do not store secrets. Database triggers prevent accidental
  edits, not changes by someone with access to the file.
- The store directory and the files in it may not be symbolic or hard links. Links in its parent directories are
  followed, so keep the store under directories that only you, or people you trust, can change. Use a local disk, not a
  network or synced folder.
- One write is at most 1 MiB. A write that waits more than five seconds for another writer fails and can be retried
  with the same request ID.
- The schema has room for imported records and documents, which cannot be revised, but this version has no command to
  add them. It also has no merge or sharing between stores.

## License

[MIT](LICENSE)
