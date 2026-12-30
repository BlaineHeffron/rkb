# RKB

RKB is a small local research store for people and agents. It keeps works, passages, claims and checks as
immutable revisions, links each claim to the exact revision it rests on, and shows when that evidence has since
changed. Records live in one SQLite database on your machine, and PDFs in files beside it. **A copy of the database alone
is not a backup:** use [`rkb-archive`](#back-up-and-restore). The software makes no network connections.

## Set up

You need Linux, Rust, Python 3.11 or newer for the tools, and SQLite with FTS5 (library and
development files). Use SQLite 3.45.1 or newer for both Rust and Python; older versions are untested and may check less.
Testing uses Linux, Rust 1.98 and Python 3.12. There are no other dependencies.

```sh
cargo build --release --locked --offline
python3 -I -B tests/check.py "$PWD/target/release/rkb"
python3 -I -B tests/split_check.py "$PWD/target/release/rkb"
python3 -I -B tests/papers_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
python3 -I -B tests/review_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
python3 -I -B tests/nfc_table.py --check  # only with Python 3.12, whose Unicode data the table in src/nfc.txt has
```

The tests use only synthetic data in temporary directories. To install, copy `target/release/rkb`,
`tools/rkb-archive`, `tools/rkb-split`, `tools/rkb-mcp`, `tools/rkb-bib` and `tools/rkb-review` into the same directory on your `PATH`. The
MCP server runs the `rkb` that sits beside it, `rkb-split` uses both `rkb` and `rkb-archive` there, and `rkb-bib` and
`rkb-review` use `rkb-mcp`.

The store is `~/.local/share/rkb` unless `RKB_HOME` or `--store DIR` names another directory. `rkb init` creates
that directory, readable only by you. Its parent must exist and the directory itself must not.

## Use

```text
rkb [--store DIR] [--project SLUG [--allow-write]] COMMAND
  init | projects | stats | doctor
  search PROJECT PHRASE [KIND|-] [LIMIT] [OFFSET]
  list PROJECT KIND|- [LIMIT] [OFFSET]
  show UID [REVISION] | history UID | links UID [LIMIT] [OFFSET]
  bib PROJECT UID|DOI|KEY|PHRASE|- [LIMIT] [OFFSET] [PDF_OFFSET] | pdf UID [OFFSET]
  entries PROJECT UID|DOI|KEY|PHRASE|- [LIMIT] [OFFSET]  (as bib, for an export)
  write REQUEST_ID  (one JSON object on standard input)
  inbox [OFFSET] | cite REQUEST_ID | attach REQUEST_ID  (only with --allow-write; the last two as write)
--project limits any command except init, doctor and write to one existing project
--allow-write also permits write there, without a project field; otherwise it only goes with projects,
  inbox, cite and attach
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

## PDFs and bibliography

A work is also a bibliographic entry, and PDFs are attached to it. Everything else that refers to the work, such as
passages and claims, uses the same UID. All of this goes through [the MCP server](#agent-access), started with
`--project SLUG`, directly or [through the queue](#connect-an-agent-to-the-queue). Reading needs nothing more. Changes
need the same permissions as `rkb_write`: `--allow-write`, and with the queue also `--write SLUG` at the service.

| Tool | Use |
| --- | --- |
| `rkb_bib` | Lists works as CSL-JSON with their PDFs, or finds them by UID, DOI, citation key or phrase |
| `rkb_export` | Gives them as CSL-JSON or BibTeX |
| `rkb_pdf` | Gives one PDF as a binary resource, after checking its digest |
| `rkb_inbox` | With `--allow-write`: shows the PDFs that you left for the project |
| `rkb_cite` | With `--allow-write`: adds or edits one entry |
| `rkb_import` | With `--allow-write`: adds up to 50 CSL-JSON items |
| `rkb_attach` | With `--allow-write`: stores a PDF from the inbox and attaches it to a work |

### From a PDF to a citation

1. **You** put the PDF in the project's inbox, a directory in the store that you make once. This is the only place that
   PDFs are taken from. Agents can name a file directly in it, but no path or address, and RKB never fetches anything.
   To let agents add PDFs themselves, [name a folder outside the store](#an-inbox-that-agents-can-fill) instead.

   ```sh
   mkdir -p -m 700 "$STORE/inbox" "$STORE/inbox/demo"
   cp paper.pdf "$STORE/inbox/demo/"
   ```

   The directory has the project's name, which must consist of ASCII letters, digits, `.`, `_` and `-` and not begin with
   `.`. Another project has no inbox, and cannot be renamed. The inbox directories may not be links.

2. **The agent** looks at the inbox, and finds out whether the work is there already:

   ```json
   rkb_inbox {}
   [{"name":"paper.pdf","size":48213,"sha256":"<digest>","problem":null,"work_count":0,"works":[]}]
   rkb_bib {"project": "demo", "find": "10.5555/demo.1"}
   []
   ```

3. It adds the work, unless there is one, and attaches the PDF:

   ```json
   rkb_cite {"request_id": "cite-1", "entry": {"type": "article-journal", "title": "Drift of an invented detector",
     "author": [{"family": "Zeta", "given": "Ann"}], "issued": {"date-parts": [[2021, 4]]},
     "container-title": "Journal of Made-up Results", "DOI": "10.5555/demo.1", "citation-key": "zeta2021drift"}}
   [{"uid":"<work uid>","revision":1}]
   rkb_attach {"request_id": "pdf-1", "work": {"uid": "<work uid>", "revision": 1}, "name": "paper.pdf",
     "sha256": "<digest>"}
   [{"uid":"<attachment uid>","revision":1}]
   ```

4. Anyone who may read finds the work with `rkb_bib`, and gets the PDF with `rkb_pdf` and the attachment's UID.
5. **You** remove the file from the inbox when you like. RKB never changes or removes it. The stored copy has the same
   bytes. A retry, with the same `request_id`, never looks at the inbox again. A new attachment of a PDF that the project
   already has does not need the file either, but if one of that name is there, it is checked and must be the same.

As for `rkb_write`, repeat the same call with the same `request_id` when an answer is lost.

### An inbox that agents can fill

With a queue, you can name a directory as the inbox of a project that may be written, such as the one where a download
tool saves papers:

```sh
rkb-queue --store "$STORE" --socket-dir "$RUN" --peer-uid "$(id -u)" --write demo --inbox demo=/path/to/downloads
```

It replaces the inbox in the store for that project. `rkb_inbox` then gives `{"folder": "/path/to/downloads"}` as a
second text, so an agent with file tools of its own can copy a PDF there and attach it, without you. The folder must
exist, outside the store, be a real directory at its canonical path, belong to you, and be writable by nobody else. This is
checked at the start and again at each use, but not who may change the directories above it. The rules for files stay the same:
no links, only names directly in the folder, and RKB never changes or removes them. Any agent that may write to the
project can attach any PDF in the folder, so keep others out of it.

### Entries

- **Fields.** `title` is required. Authors keep their order. Missing identifiers are simply absent, and `rkb_export`
  lists them for each work. Fields that RKB does not know are kept. DOIs are stored in lower case without a link before
  them, dates as numbers, and text in one Unicode form (NFC). `id` is not stored: if it looks like a citation key and there is no
  `citation-key`, it becomes that. An export has the citation key as `id`, or else `rkb-` and the UID. A key may have ASCII
  letters, digits and `_:.+/@!?*&;|-`, but not that form. If imported works share a key or have an unusable one, they are
  exported without it, and the export says so. An `id` in an older record was never checked as a key, so an export leaves it out.
- **Finding by DOI.** If all of `find` is a DOI, alone, after `doi:` or as a `doi.org` link, only works whose own DOI is the
  same are found. ASCII case, Unicode form and white space around it do not count. A work that only mentions it, or has it
  as citation key, is not found: use `rkb_search` for that. Any other text is a UID, a citation key or a phrase, and one
  that ends with a DOI, such as a publisher's link, also finds the work with that DOI. In records from earlier versions
  and imports, only what an export would give as DOI counts as one, also for duplicates.
- **Dates.** A date may lack its day, or its month and day: `[2020, 5]`, `[2020, 5, null]` and `[2020, "", ""]` are fine,
  and a date without any part is left out. One with a gap before a later part, such as `[2020, null, 5]`, is refused, and
  so is a range without its beginning or end. An older entry with such a date is listed under `skipped` in an export.
  Early versions of `rkb_cite` and `rkb_import` closed such a gap before they stored the entry. Repeating such a request
  now is refused, instead of giving its receipt again. The stored entry, its receipt and a retry of the stored record
  through `rkb_write` stay as they were. Check its date, and correct it with an edit.
- **Editing.** Give the whole new entry, with `uid` and `expected` from `entry` in `rkb_bib`. This adds a revision.
  `CONFLICT` means that someone else was first. Links from the PDF and from other records then count as stale until they
  are renewed, but the PDF stays attached.
- **Duplicates.** An entry is refused if another work in the project has the same DOI or citation key, or the same title
  without a different DOI or year. Case, spaces and punctuation in titles do not count. The answer names the
  other work and what differs, for example `DUPLICATE DOI: <uid>; conflicting: title`. Nothing is merged for you: edit
  that work, or use it as it is. If two works really share a title, name the others in `distinct_from`.
- **Imported works, and works written with `rkb_write`,** may have no entry: `entry` is `null`. They are found and
  exported with their title, and a DOI or URL if `body` has one under that name. To describe one, call `rkb_cite` with
  `about`, its UID and revision. The entry is then kept in a note linked to the work, which itself stays as it was.
  Repeat `about` when you edit such an entry. It cannot be moved to another work.
- **With `rkb_write`, the queue or the command line** the same rules hold: a work with `csl` in its `body` is an entry, and
  cannot be a duplicate or stop being one. These ways do not tidy an entry as `rkb_cite` does. They answer `invalid entry`
  unless `csl` is an object without `id`, its text is in NFC (a DOI may have another form, but is compared in NFC), the
  fields named for `rkb_cite` have the right types and are not `null`, text fields among them are not blank, dates are
  whole numbers in `date-parts`, a DOI is in lower case without a link, and `rkb-mcp` can read every number. Empty
  `author` and `issued`, and `null` in fields that RKB does not know, are accepted and left out of an export. Lists and objects may be nested 400 deep. Such records from earlier versions stay readable, count as
  duplicates in the same way, and their retries still give the original receipt.

### PDFs

- A PDF has at most 64 MiB, must begin with a version, and must end with the place of its cross-reference table or stream,
  which must begin there. This finds most files that were cut off, but does not prove that one is whole: RKB does not
  check the rest of the trailer or stream, or the pages. It does not read or search the text.
- `rkb_inbox` names at most 1000 works that have a PDF already, and their number as `work_count`.
- The same bytes are stored once, however many works or projects use them. The same PDF cannot be attached to one work
  twice. Whether another project has it is not shown.
- `rkb_bib` lists at most 20 PDFs of each work, with titles cut to 200 characters, and their number as `pdf_count`. Use
  `pdf_offset` to see the others, and `rkb_show` for a whole title.
- Links, hard links, special files and names that begin with a dot are refused. So is a file that has changed since
  `rkb_inbox` showed it.
- An attachment is a note with a `context` link to its work. To correct its title, or to move it to another work, revise it
  with `rkb_write`. It cannot be moved to a work that has the same PDF. Without the link it no longer belongs to any work. Its PDF is kept.

### Exchange files with other tools

`rkb-bib` imports a whole CSL-JSON file, as Zotero and others export it, and exports the whole bibliography. What follows
`--` are the arguments of `rkb-mcp`, here through a queue:

```sh
rkb-bib import my-library-1 library.json -- --socket "$RUN/queue.sock" --project demo --allow-write
rkb-bib export bibtex -- --socket "$RUN/queue.sock" --project demo > demo.bib
```

Both send a bibliography in parts. The largest `offset` is 1,000,000. If an export needs
another part beyond that, `rkb-bib` stops with exit status 1 and writes nothing to standard output. If an entry changes between two parts of an export,
`rkb-bib` stops with exit status 1 and writes nothing to standard output: run it again. Other records and PDFs may change
meanwhile. An agent that puts pages of `rkb_export` together must check that all pages with works have the same `state`. An
empty page, which may be the last, has none. One item can have about 0.5 MiB: its record is limited to
1 MiB and holds an abstract twice, once to be searched. With
`rkb_import` and `rkb_export` themselves, an agent must use fewer items or a smaller `limit` when a request exceeds 8 MiB
or a result of the queue 2 MiB.

The import prints one line for each item. Refused ones, whatever is wrong with them, do not stop it, but make the exit status 1. Existing
entries are never changed. To retry, use the same request ID and the same file. BibTeX is only exported, and holds the
common fields. CSL-JSON keeps everything.

### Reviewed metadata and evidence

`rkb-review` turns search metadata and reviewed findings into entries and an evidence graph. First see whether you need it:

| You have | Use |
| --- | --- |
| CSL-JSON for works that are not in the project | `rkb_import` or `rkb-bib import`. They never change or describe an existing work |
| One work, new or without an entry | `rkb_cite`, with `about` for the existing one |
| Search metadata (`authors` as text, `year`, `id`) for many works, which may exist as plain works | `rkb-review plan --sources-only` |
| Passages, claims, checks and a synthesis that depend on each other | `rkb-review plan` |

An importer may have written plain works whose `body` has `id`, `authors`, `year` and `url`. `rkb_bib` shows only their
title and URL. `rkb-review` compares the rest with your metadata and describes such a work through `rkb_cite` with `about`:
its UID, revision and body stay, and so does every claim pinned to it.

```sh
R="rkb-review --socket $RUN/queue.sock --project demo"    # or --store DIR, while no queue runs
$R inventory                                              # each work: identifiers, what its entry lacks, outdated or not
$R plan reviewed.jsonl --batch audit-01 --sources-only --existing-only > plan.json
$R apply plan.json --allow-write > receipts.jsonl
$R trace UID                                              # from a synthesis or claim down to its works
```

**Only `apply` with `--allow-write` writes.** Read the plan before that. Each source has a `binding`: `describe` or `reuse` an
exact revision, or `create`. `--existing-only` refuses `create`. `--sources-only` takes just the bibliographic fields of each
line, and equal ones once. It drops `claim`, `locator`, `access`, `limitation` and all else: those need review as a graph.

**Rows.** Without `--sources-only`, a line has a `key` of your choice and one of these. A pin names the key of an earlier line:

```json
{"key": "w", "source": {"title": "An invented survey", "id": "doi:10.5555/demo.2", "authors": ["A. Zeta"], "year": 2022}}
{"key": "old", "use": {"uid": "<claim uid>", "revision": 1}}
{"key": "p", "record": {"kind": "passage", "title": "Result", "text": "The quoted sentence.", "body": {"locator": "p. 4", "access": "full text"}, "pins": [{"rel": "quotes", "key": "w"}]}}
{"key": "c", "record": {"kind": "claim", "title": "Claim", "text": "What it shows.", "body": {"limitation": "One sample"}, "pins": [{"rel": "basis", "key": "p"}]}}
{"key": "k", "record": {"kind": "check", "title": "Check", "text": "Read p. 4.", "body": {"outcome": "pass"}, "pins": [{"rel": "checks", "key": "c"}]}}
{"key": "s", "record": {"kind": "note", "title": "Synthesis", "text": "Taken together.", "body": {}, "pins": [{"rel": "context", "key": "k"}, {"rel": "context", "key": "old"}]}}
```

A claim directly on a work needs its own `locator`.

- **Sources** need a title, authors in order, a whole-number year and one DOI, one arXiv number, or one of each. These may be in `id`,
  `doi`, `arxiv`, `arxiv_id` or `url`. All versions of an arXiv paper are one work, and the version given is kept.
  A source that names another version than a stored one, or none, is refused.
  Optional are `venue`, `type` (a CSL type) and `citation-key`.
- **arXiv numbers** are `2101.12345`, or `hep-th/9901001` with an archive of the time until March 2007, each also with a version. A subject
  class is dropped: `math.GT/0309136` is `math/0309136`. They may follow `arXiv:`, `10.48550/arXiv.` (also as a `doi.org` link)
  or `https://arxiv.org/abs/` or `/pdf/`. Without one of these, and outside `arxiv` and `arxiv_id`, a number counts only if its subject
  class is known and its form fits its year and month. Any other `id`, such as `pubmed/1234567`, identifies nothing here.
- **Matches** are by DOI or arXiv number. The plan is refused if several works match, only the title does, or the title,
  year, authors, URL or an identifier differs from what is stored, also if a stored one would no longer show. An existing
  entry must be equal to the one planned, and must describe the current revision of its work. Nothing is chosen or merged
  for you: settle it with `rkb_cite`, or name the work with `use`.
- **Conflicts** that RKB would refuse are found by `plan`, and again by `apply` before its first row: a citation key that another work
  or source has, in capitals or not, another work of the same title that nothing tells apart, and an entry over 1 MiB.
- **Malformed works,** as an old import may have left them, do not stop a scan. `inventory` lists the fields concerned under `malformed`.
  A source that matches such a work, or whose identifier is somewhere in such a field, is refused: describe the work with `rkb_cite`.
- **Not atomic.** `apply` stores row by row and prints a receipt for each. If it stops, the rows before stay. After an unknown
  outcome or a closed queue, apply the same plan again: stored rows give the same receipts. After a refusal, correct the
  cause and plan again with the same batch and keys. A stored row cannot be changed this way, and another batch or key
  makes new records. If a record was revised since, `apply` stops instead of using either revision.
- **Stale links** of the records used are printed at the end of `apply`. `trace` follows only current links, lists stale ones with
  the revision they name, and warns if a passage, or a claim directly on a work, lacks `locator` or `access`.

RKB itself does not compare arXiv numbers, so let one `apply` run at a time. If the bibliography changes during a scan, the scan is
refused. A scan reads each work by itself, so a large project takes a while. With `--store`, even reading takes the lock of the
store. The tool checks form, not truth: `access`, `outcome` and the locator are what the reviewer says.

### Stores from earlier versions

**The schema has not changed,** so there is nothing to convert. Entries and attachments are ordinary records, with the
tables for documents that every store has. An earlier version can still read, back up, restore and split the store, but
does not offer these tools. [How to upgrade, and to go back](RUNBOOK.md#upgrade-and-go-back).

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

`doctor` checks the database, its search index, revision sequences, project boundaries, and that every listed document is
there and unchanged. It reads every document, so it can take a while. The inbox is not part of a backup. Files in
`documents` that no record lists, which an interrupted attachment can leave, are ignored and not backed up. If a run is killed, a `tmp*` directory holding a partial copy may remain beside the destination.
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

It offers `rkb_projects`, `rkb_search`, `rkb_list`, `rkb_show` and `rkb_links`, and for a single project also
[`rkb_bib`, `rkb_export` and `rkb_pdf`](#pdfs-and-bibliography). It has no write tool, unless you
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
`"args": ["--project", "SLUG", "--allow-write"]`. This adds `rkb_write`, `rkb_inbox`, `rkb_cite`,
`rkb_import` and `rkb_attach`. They cannot delete, create projects, take files from outside the project's inbox or reach
another project. The server exits at startup if the store cannot be written or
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

`--inbox SLUG=DIR` names an [inbox outside the store](#an-inbox-that-agents-can-fill). To run the queue as a service, and for
what it does after a crash, see the [runbook](RUNBOOK.md#run-it-as-a-service). `rkb-provision` sets up such a service with
a new, empty library [for a repository](RUNBOOK.md#set-up-a-library-for-a-repository).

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

`cite` or `attach` in place of `write` adds the rules for [an entry or a PDF](#pdfs-and-bibliography). The record is the
one that `rkb-mcp` makes from its arguments.

A read has its own header, and its result has a line of its own. `ACCESS` is `read`, or `write` to be refused unless
the project may be written:

```text
client:  rkb-read/1  ACCESS  SLUG  LENGTH
service: go
client:  the query, of at most 4096 bytes, and nothing after it
service: rows  SIZE, then exactly SIZE bytes: what `rkb` would print. Then closes the connection
```

A query is one of these, with every argument given, except perhaps `PDF_OFFSET`, and a NUL byte between them: `projects`,
`search PROJECT PHRASE KIND|- LIMIT OFFSET`, `list PROJECT KIND|- LIMIT OFFSET`, `show UID`, `links UID LIMIT OFFSET`,
`bib PROJECT FIND|- LIMIT OFFSET [PDF_OFFSET]`, `entries PROJECT FIND|- LIMIT OFFSET`, which has the `state` of the
bibliography in place of PDFs, `pdf UID OFFSET` for up to 512 KiB of a document as hex, or, with `ACCESS` `write`,
`inbox OFFSET` or `folder`, the inbox outside the store or `null`. It sees only the project in the header. With `ACCESS` `write`, `projects` also proves that a write could start. In place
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
python3 -I -B tests/papers_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
python3 -I -B tests/review_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
python3 -I -B tests/start_check.py "$PWD/target/release/rkb" "$PWD/target/release/rkb-queue"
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
- A PDF is untrusted too. `rkb_pdf` returns its bytes, and whatever opens them must be ready for a hostile file.
- The schema has room for imported records, which cannot be revised, but this version has no command to add them. It also
  has no merge or sharing between stores.

## License

[MIT](LICENSE). The tables in `src/nfc.txt` and `ZEROS` in `src/papers.rs` come from the Unicode Character Database, copyright
Unicode, Inc., under the [Unicode License](LICENSE-UNICODE).
