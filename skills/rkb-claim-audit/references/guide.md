# Discovery and usage guide

For research coordinators who start an audit, and for agents that find some tools missing.

## What you get

One claim, checked against one RKB project and Paper Search. The result is a report with a verdict, and, if you
approve it, one record in RKB. Zotero and Nodus are not needed.

Ask for it like this:

> Audit this claim with rkb-claim-audit: "Coating Q7 halves the drift of sensor S1 at 20 C." Read only.

> Audit RKB claim `<uid>`. Show me what you would store before you store it.

The skill is the directory `skills/rkb-claim-audit`. This change does not install it. Until someone does, point the
agent at its `SKILL.md`.

## Which case is it?

| Case | How to tell | What to do |
| --- | --- | --- |
| **Known scope** | The session lists RKB tools, or the operator says that the repository is mapped | Use it. If the session lacks the tools, [start one that has them](#start-a-session-with-rkb) |
| **New project** | A Git repository, and the user confirms that it has no library anywhere and wants an empty one | [Set it up](#set-up-a-new-project), as a separate task |
| **Existing library, no mapping** | The user names a store or command that already holds records | Read it [with its command](#a-library-with-only-a-command), or let the operator [adopt it](#adopt-a-populated-library) |
| **Unknown** | None of these is certain | Ask. An empty library beside a full one looks like success and gives wrong audits |

A coordinator that has Paper Search but no RKB tools is an ordinary case. It does not mean that there is no library.

## Start a session with RKB

These are rules of Cadre, a launcher for agent sessions. Another MCP client is configured as in RKB's
[README](../../../README.md#agent-access).

| Profile | Servers | For |
| --- | --- | --- |
| `papers-rkb` | `paper-search`, `rkb` | Audits that store nothing |
| `papers-rkb-write` | `paper-search`, `rkb-write` | Audits that may store an approved result |

- Start with `papers-rkb`. A running read session never becomes a write session; start a new one to store the result.
- `rkb` and `rkb-write` together are refused. In a room, each seat must choose or remove `rkb-write` itself.
- Cadre takes the project from the main repository of the working directory. A registered worktree counts, a separate
  clone does not. It never takes the project from a directory name or a prompt.
- Cadre shows no approval prompt of its own for writes. The skill's plan and your approval are the only ones to count
  on.
- RKB sessions run only on the hub, not on worker machines.

A refused launch changes nothing in RKB, and its code says which case you have:

| Code | Meaning for the audit |
| --- | --- |
| `rkb_project_unmapped` | No mapping for this repository. There may still be a library: ask before any setup |
| `rkb_write_needs_queue` | The project is read-only here, without a queue. Use `papers-rkb` |
| `rkb_scope_unverified` | The project could not be opened: with a queue, it is stopped, holds the project or forbids this access. The operator looks; do not set up another |
| `mcp_server_unconfigured`, `rkb_not_configured`, `rkb_store_missing`, `rkb_project_map_invalid` | The operator must correct the configuration |

## Set up a new project

Only for a repository that has no library, and only when the user asks for one. A coordinator calls
`ensure_rkb_project` on Cadre's `dueno` server with `workDir`. It needs a Git main checkout or a registered worktree.

- `ready`: there is now a new, **empty** project. An audit there finds nothing until somebody adds sources.
- `already_mapped`: nothing was changed or checked. The queue may still be down.

**It is not a way to look.** On an unmapped repository the same call creates a library. It cannot take an existing
store, and does not add a repository to an existing project.

## Adopt a populated library

This is work for the operator, not for the audit, and never needs a second library or a copy of the records.

- **In a Git repository:** the operator adds the main checkout to Cadre's project map, for the project that exists.
  With only `checkouts`, Cadre reads the store in `CADRE_RKB_HOME` directly, read-only. For another store, or for
  writing, the entry also needs the `socket` of a queue that runs on the *existing* store. See [Start and
  open](../../../RUNBOOK.md#start-and-open). RKB calls the queue a prototype that is not ready for real records, so
  that is the operator's decision.
- **Without a Git root:** Cadre cannot map it. Do not run `git init`, map an unrelated repository or make another
  library for it. Use its command.

## A library with only a command

A local library may have just `rkb`, or a wrapper that sets the store. It needs no Git root, mapping or MCP server.
Use exactly the command and project that the user gave. Read a wrapper's help or text first: it must pass these
commands on unchanged. Then find out whether a queue has the store.

**Stopped.** Reads go through the lock. Check first that the directory exists, because `flock` may create a missing
path:

```sh
test -d "$STORE" && flock -n "$STORE" rkb --store "$STORE" --project demo search demo "drift" - 50 0
```

**Queued.** If the directory exists, but that prints nothing and exits with 1, a queue or maintenance has the store. An RKB error also exits
with 1, but prints a line that begins with `rkb:`. Do not run the command without `flock`, and do not stop the queue.
Use a session whose `rkb-mcp` has the `--socket` of that queue, or report the library as not searched.

**With a wrapper,** the lock must be real too. Either you know the store and put the wrapper in place of `rkb --store
"$STORE"` above, or the wrapper's own text shows that it runs `rkb` under `flock -n` on that store. Then leave out
your `flock`, but keep `test -d`: with both locks, it looks as if a queue were running. If neither is so, do not read or write through it, and
report the library as not searched. That somebody says the queue is stopped is not enough: it can start at any moment.

| Audit step | Command after `--project SLUG` |
| --- | --- |
| Confirm the scope | `projects` |
| Search, browse | `search SLUG PHRASE KIND LIMIT OFFSET`, `list SLUG KIND LIMIT OFFSET`, with `-` for any kind |
| Read | `show UID`, and also `show UID REVISION` and `history UID`, which the MCP tools lack |
| Follow links | `links UID LIMIT OFFSET` |
| Find by DOI, list metadata | `bib SLUG DOI LIMIT OFFSET`, or `-` in place of the DOI for all works |

Always give `--project`: without it, other projects are readable. A limit may be up to 200. Older revisions let you
read the exact wording that a stale link pinned.

**Storing** through the command is only for a session without RKB tools, if the user explicitly authorized writing
with it. It is never a way around a read-only or refused server. It is possible for passages, notes and checks, with
the same plan and approval, while the queue is stopped. The directory check and the lock are needed here too, also
with a wrapper. Save the record in a file, without `project`, and send the same file again to retry. Input is
compared byte for byte:

```sh
test -d "$STORE" && flock -n "$STORE" rkb --store "$STORE" --project demo --allow-write write ca-7f3k-1 < record.json
```

Do not retry through `rkb-mcp` what was sent this way, or the reverse, and never leave out `--project`: that is a
different set of request IDs. The command has no simple way to add a work, so list a missing one in
`body.evidence`, by its DOI or, without one, as `source`.

## If something is missing

| Situation | The audit still gives | It must say |
| --- | --- | --- |
| No RKB | Verdict from Paper Search, confidence `low` | RKB was not searched, nothing was stored |
| RKB read-only | Full verdict, and the plan as text if the user asked to store | Not stored, and why. No command is used instead |
| No `rkb_bib` (server open to every project) | Full verdict, works found by title | No lookup by DOI, so a work may have been missed |
| RKB fails in the middle | Verdict from what was read | Which searches failed; not "no records" |
| No public search | Verdict from RKB and local papers, confidence `low` | Contrary public evidence was not sought |
| No local search | Full verdict | Own papers outside RKB were not searched |
| No RKB and no Paper Search | `insufficient evidence`, confidence `low` | That nothing was searched, and which tools are needed |
| The project is not the requested one | As for "No RKB" | Which project the server has, and that it was not used |
| The search for an earlier audit is incomplete | Full verdict | Nothing was stored, because a duplicate cannot be ruled out |

## Limits

- The verdict is a judgment. A stored `pass` records it and does not make it true.
- RKB cannot stop two agents that audit the same claim at the same moment from storing one record each. The next audit
  shows both.
- RKB does not read PDFs. `rkb_pdf` gives the bytes, and text counts as `passage` only if a tool really read it.
- This repository has no schema of Paper Search. The skill relies only on the names `search_papers` and
  `search_local`; their parameters and results come from the session's own tool list.
