# LLPM — LLM Project Manager

A CLI tool for stateless, markdown-based project management designed for LLM
multi-agent workflows. All state lives in markdown files with YAML frontmatter;
the CLI handles ID generation, status validation, blocker resolution, and date
tracking.

## Quick start

```bash
uv sync                    # install deps
uv run llpm --help         # see all commands
uv run llpm init           # set up llpm/tickets/ and llpm/templates/
uv run pytest -x -v        # run the test suite
```

See `llpm help` (or `CLAUDE.md`) for the full command reference.

## Gist: the ticket in one plain sentence

Agent-written titles are hard to read at a glance, and a planning chat that
only says "TASK-021" leaves you asking what that was. Every ticket can carry a
`gist`, one plain sentence of at most 160 characters saying what it gets done:

```bash
llpm create task "Scope MdTreeStore cache to one service call" \
  --gist "Stop the board showing stale statuses until a restart"
llpm set TASK-021 gist="Stop the board showing stale statuses until a restart"
```

`list`, `board`, `backlog` and `next` print the gist in place of the title;
`show` and `--json` carry both. A ticket created without one gets a `Hint:`
line back (MCP's `create_ticket` returns it as `hint`), so agents are nudged
by the tool itself, not by instructions copied into each project's CLAUDE.md.

## Which model a ticket runs on (`model_tier`, `model`)

A planner can write down what a ticket should run on. `model_tier` is `heavy`,
`standard` or `light` (the bundled templates start at `standard`). `model` names
one exactly:

```bash
llpm set TASK-012 model=opus-5.2
llpm set TASK-012 model=null         # clear it
```

Any text is accepted: providers and version names change, and whatever starts
the worker resolves the name. llpm keeps it, shows it in `show`, `list`,
`board`, `backlog` and `next`, and carries it in `--json`; it starts nothing.
`model` alone is enough, so `lint` reports `no-tier` only when both are unset.
Where both are set, the model is the one to run. `--tier` filters on
`model_tier` alone.

## Replacing a ticket's body

`create` writes a ticket's first body; this replaces it, on either store:

```bash
llpm body TASK-012 --file spec.md
cat spec.md | llpm body TASK-012
```

The whole body is replaced. The frontmatter is kept and only `updated` moves,
so the file holds the body alone. An empty input is refused, and a body that is
already the same writes nothing. The same call is
`PUT /<board>/tickets/<id>/body` (`{"body": "..."}`) over HTTP and the
`set_body` tool over MCP.

## Several tickets in one call

`status`, `set` and `archive` take several ids:

```bash
llpm set TASK-001 TASK-002 TASK-003 tags=aged     # ids, then field=value
llpm status TASK-001 TASK-002 TASK-003 complete   # ids, then the status
llpm status TASK-001 TASK-002 review --awaiting human-verify
llpm archive TASK-001 TASK-002 TASK-003
```

Every id and value is checked before anything is written: one unknown id or bad
value changes nothing, and the error names it. With options, write them after
the status.

On a vault board `set` and `status` still read each ticket, then write them all
in one `POST /api/v1/notes:batch`, which is one vault commit (up to 500
tickets a batch). A vault without that route gets one write per ticket.
`archive` moves one ticket at a time, because the vault has no batch move; each
move takes the vault a few seconds, so archiving many is still slow.

A check cannot cover a failure during the writing itself (the vault dropping
out, or an outside tracker refusing the third card of five). The error then
says what was already changed.

## A ticket out to a file and back (`export` / `import`)

A worker that has only file tools can still work a ticket: write it out, let
the worker read and edit the file, read it back.

```bash
llpm export TASK-012 --to work/ticket.md            # one ticket, one file
llpm export TASK-012 TASK-014 --to work/            # one <ID>.md each
llpm export FEAT-003 --children --to work/          # the feature's tickets
llpm import TASK-012 --from work/ticket.md
llpm import --from work/                            # every exported ticket in it
```

The file is the ticket as a `dir` store keeps it (frontmatter and markdown
body) plus one key, `export_base`, a digest of the body as exported. **Only the
body comes back.** Edits to the frontmatter are ignored: a status or a field
changes by a command.

`import` is refused, naming the ticket, if the ticket's body changed in the
store after the export (or the file lost its `export_base`), and then nothing
is written, for any file in the folder. `--force` overwrites the store's body
with an edited file's; a file nobody edited is never written back. An import
updates the file's `export_base`, so more edits to the same file import too
without a new export. `export` overwrites the
files it writes, so import a worker's edits before exporting over them.

**In a script that starts workers**, the script makes every llpm call and the
worker makes none:

```bash
set -e
llpm export "$ID" --to "$WORKDIR/ticket.md"
llpm status "$ID" in-progress
run_worker "$WORKDIR"        # told: ticket.md is your spec; add notes under ## Worklog
if llpm import "$ID" --from "$WORKDIR/ticket.md"; then
    llpm status "$ID" review
else
    echo "$ID changed while the worker ran; its file is kept at $WORKDIR" >&2
fi
```

Run these from the board's checkout (or set `LLPM_DOCS_ROOT`). `WORKDIR` can be
on another machine: copy the file there and back. On the vault store one ticket
costs one request to export, one to import an unedited file, and two (a read
and a write) to import an edited one.

## Store configuration

By default LLPM stores tickets on the local filesystem under `./llpm/`. The
store is resolved in this order:

1. `--docs-root` flag (forces a local dir store)
2. `LLPM_DOCS_ROOT` env var (forces a local dir store)
3. `.llpm/config.toml`, discovered by walking up from the current directory
4. Default: `./llpm/`

### `.llpm/config.toml`

Local directory store (the default):

```toml
[store]
kind = "dir"
root = "./llpm"      # resolved relative to the config file
```

Vault store (tickets kept in the agent-memory / markdown-tree-service vault over
its HTTP API):

```toml
[store]
kind = "mdtree"
url  = "https://agent-memory.home.lab"
stem = "myrepo"                        # repos.<stem>.llpm.* namespace
ca   = "/path/to/rootCA.pem"           # optional — see TLS trust below
```

## What is ready, and what to do next

`llpm list --ready` is the facts: every ticket whose stored status is `open`,
that nothing blocks (`blockers`, `waits_on`), and that is not a person's card.
Missing criteria, effort or model take nothing off the list. With `--json` each
ticket also carries

- `problems`: what `llpm lint` says about it (`open-children`, `no-ac`,
  `no-effort`, `no-tier`, `requires-human`, `undeclared-field`), `[]` when nothing. `open-children`
  means unfinished tickets sit below it (an epic, a feature split into tasks),
  so the work is those;
- `after_satisfied`: whether everything it should come `after` is finished;
- `top_parent` and `top_parent_priority`: the top of its parent chain (usually
  its epic) and that ticket's priority; both `null` for a ticket with no parent.

`llpm next` is one ordering over that list, for convenience. It leaves out the
tickets with a problem the board holds back, and sorts the rest by priority,
then the priority of the top parent, then `after`, then id. So a planner sets
what matters once, on the epic: between two `medium` tickets, the one under the
`high` epic comes first. A ticket with no parent uses its own priority there.
Every input to that order is something a planner set on the tickets. Nothing
requires `next`: a caller that wants to decide for itself reads
`llpm list --ready --json`.

```bash
llpm list --ready --json               # the facts, to choose from
llpm list --ready --type task --tier light
llpm next                              # the first ticket in llpm's ordering
llpm next --type task,feature -n 5
```

With nothing to offer, `next` says how many open tickets each reason held back.
Neither command writes anything; claiming is `llpm status <ID> in-progress`.

The board says what its criteria section is called and what `next` holds back
(see "Board settings"). These are the defaults:

```toml
[dispatch]
criteria_heading = { task = "Acceptance Criteria", feature = "Verification" }
hold_back = ["open-children", "no-ac", "requires-human", "no-tier"]   # add "no-effort" to require a size
```

A board whose specs say `## Done when` sets `criteria_heading = { task = "Done when" }`;
types it does not name keep their default.

The HTTP API takes the same filters (`GET /<board>/tickets?ready=true&type=task&tier=light`,
`GET /<board>/next?type=task`), as do the MCP tools `list_tickets` and `next_tickets`.

## Review queues: filtering `llpm list`

Tickets in review wait on different people, so each queue is one call:

```bash
llpm list --status review --awaiting human-verify   # waiting on someone to try it
llpm list --awaiting reviewer,human-answer          # several values
llpm list --parent FEAT-020                         # a feature's or epic's children
llpm list --awaiting human-verify --older-than 14   # untouched for more than 14 days
```

- `--awaiting` takes `reviewer`, `push`, `deploy`, `human-verify` or
  `human-answer`; anything else is refused. A ticket in review that names
  nothing counts as waiting on `reviewer`.
- `--status` matches the derived status: `--status blocked` finds the blocked
  tickets, and `--status open` never includes one. `--stored-status` filters on
  what a ticket is stored as, whatever blocks it, so `--status blocked
  --stored-status review` is the review tickets something blocks.
- `--older-than DAYS` compares the `updated` date: 14 means at least 15 days ago.

The filters combine with each other and with `--type`, `--tier` and `--ready`,
work with `--json`, and are query parameters over HTTP
(`GET /<board>/tickets?awaiting=human-verify&older_than=14`).

## Board settings (`llpm config`)

A board's settings live with the board, so the CLI, the HTTP API (`llpm serve`,
or an app that mounts it) and MCP all follow the same ones on every machine.

| Board | Where its settings are |
|---|---|
| Vault (`mdtree`) | The note `repos.<board>.llpm.config`, beside the tickets. Its frontmatter is the settings, so they can be read and changed on the web. |
| Local directory (`dir`) | `.llpm/config.toml` in the project |

```yaml
---
intake:
  auto_approve: [task]     # agent-filed tickets of these types may land open, not draft
  require_goal: warn       # off | warn | enforce: what `llpm orphans` reports
dispatch:
  criteria_heading:
    task: Done when        # the section that says what proves a task's work
  hold_back: [open-children, no-ac, requires-human, no-tier]   # what keeps a ticket out of `llpm next`
fields:                    # the board's own fields, see below
  checks: list
---
```

In `.llpm/config.toml` each section is spelled as a table:

```toml
[intake]
auto_approve = ["task"]
require_goal = "warn"
```

```bash
llpm config           # each setting in force, and whether the note or the local file set it
llpm config push      # copy the local file's board settings into the note, once
```

- A vault board with no note follows the local file, and so does any section the
  note lacks. Where both have a section, the note's is used whole: the two are
  not mixed setting by setting.
- `push` refuses when the note exists. Edit the note from then on.
- Settings are read on every call, so a running server follows an edit at once.
- A note or file that cannot be parsed is an error, not a silent default.
- `[store]` and `[tracker]` always stay in the local file: one says where the
  board is, the other names a key held on that machine.

### Fields of the board's own (`[fields]`)

A board can keep facts on its tickets that llpm itself does not understand, for
whatever starts the work to read. Each is declared with a name and what it may
hold:

```toml
[fields]
checks = "list"                  # a list of strings
load   = ["light", "heavy"]      # one of these words
why    = "text"
```

```yaml
fields:                          # the same, in a vault board's settings note
  checks: list
  load: [light, heavy]
  why: text
```

```bash
llpm set TASK-012 checks=turned,sim load=heavy
llpm list --ready --json         # each ticket carries "checks": ["turned", "sim"], "load": "heavy"
```

- llpm stores the value, checks it against the declaration, shows it in `show`
  and carries it as a key of its own in every ticket's JSON (`null`, or `[]` for
  a list, when unset) and in `export`. It gives it no other meaning.
- `null` clears a field. A declared word wins over that: where `none` is one of
  the words, `load=none` stores it.
- A name llpm uses itself cannot be declared. In a note, quote words YAML reads
  as something else (`"yes"`, `"no"`, `"1"`).
- `llpm set` refuses a name that is neither llpm's nor declared, and so do the
  API's `PATCH` and MCP's `set_fields`.
- A key already on a ticket that nobody declared is left alone. `llpm lint`
  reports it as `undeclared-field` (`--status all` covers the whole board).
  `llpm next` still offers the ticket unless the board adds that code to
  `hold_back`.
- A declaration that cannot be used is an error wherever tickets are listed or
  shown, like any other broken setting.

## Outside trackers (`[tracker]`)

A repo that shares a tracker with other people (a Kaneo board, GitHub issues)
can still have an llpm board. Add a `[tracker]` table and the tracker's cards
are mirrored into the board as tickets. People who use the tracker directly
never need llpm, and never see it.

**The cards are people's; the work is llpm's.** A card says what someone wants
("towns load slowly"). The tickets that get it done (profile it, fix it, measure
again) are ordinary llpm tickets that the tracker never hears of. Each names the
card it serves as its `parent`, so several tickets can serve one card, and a
ticket that serves none is fine:

```bash
llpm create task "Profile the town load" --parent DS-70   # TASK-001: no card is made
llpm cards                           # each open card and the work below it
llpm status DS-70 review --awaiting human-verify \
     --note "Towns load in half the time. Try a Huge one."   # hand the card back
```

On a board with an `alias_pattern`, llpm's own tickets take the same handle a
card would: one titled "T301 wind" answers to `T301` (`llpm show T301`), and a
number another ticket already has is refused.

`llpm cards` says what each card is owed: no work planned, work in flight, or
`HAND BACK` when all of its work is done and the card has not moved. Moving it
is the one thing llpm writes to the tracker for a card, and it is always a
command someone ran: nothing moves a card by itself. `llpm next` hands out the
work below a card, never the card.

A card an agent wrote can leave the board without losing its history:
`llpm detach DS-115 DS-116` makes those tickets llpm's own (same id, aliases,
body and edges). The cards are not touched; removing them is a person's call,
and until then `llpm pull` reports the tickets as detached and leaves them alone.

Set `create = "tracker"` in `[tracker]` for the other kind of board, where the
tracker is the whole task list and `llpm create` should make a card.

On a mirrored ticket each field has one owner, so there is nothing to merge:

| Owner | Fields | How a change travels |
|---|---|---|
| The tracker | which tasks exist, id, title, status, blockers, parent | `llpm pull` copies it into the mirror. A change made through llpm goes to the tracker first and reaches the ticket only if the tracker accepted it. |
| llpm | body, work log, notes below the ticket, `model_tier`, `model`, `effort`, tags | Stays in llpm. A pull never touches it. |

```toml
[tracker]
kind = "kaneo"
url = "https://board.example.com"
project = "DS"                    # the project's key: the "DS" of DS-12
api_key_env = "KANEO_API_KEY"     # the NAME of the variable holding the key
alias_pattern = '^(T\d+)\b'       # optional: a card titled "T130 ..." answers to T130
# create = "tracker"              # `llpm create` makes a card; the default, "local", makes an llpm ticket

[tracker.status]                  # tracker status -> llpm status
"Ideas"       = "draft"
"To Do"       = "open"
"In Progress" = "in-progress"
"In Review"   = "review"
"To test"     = "review:human-verify"   # review, with its awaiting value
"Done"        = "complete"

[tracker.status_out]              # llpm status -> tracker status, where the table
closed  = "Done"                  # above has no row for it
planned = "To Do"
```

The config file is in source control, so it names the variable that holds the
key and never the key.

```bash
llpm pull --dry-run                  # what a pull would change
llpm pull                            # mirror the tracker; the first pull is the backfill
llpm status DS-12 review --note "42 passed"   # moves the card, leaves the note as a comment
llpm status T130 in-progress         # an alias works anywhere an id does
llpm blocker add DS-12 --blocked-by DS-10     # the tracker holds the relation
llpm comment DS-12 "second look: merge"
llpm create task "T140 wind"         # with create = "tracker": the tracker makes the card and gives the id
```

What to expect:

- **The tracker's id is the llpm id** (`DS-12`). Nothing maps one to the other.
- **A refused write changes nothing.** If the tracker says no or cannot be
  reached, the command fails with the tracker's own words and the ticket is
  left as it was. Over the HTTP API that is a 502.
- **Status follows the tracker only when the tracker moved.** Several llpm
  statuses can share one column (`planned` and `open` both "To Do"). A pull
  leaves the llpm status alone until the card changes column.
- **Nothing is deleted.** A task that is gone from the tracker is reported by
  `llpm pull` and its ticket stays.
- **A column the table does not know is a warning**, and that ticket's llpm
  status is left alone until you add the row.
- **A process without the `[tracker]` table cannot change what the tracker
  owns.** A mirrored ticket carries `tracker:` in its frontmatter, so `llpm
  serve --vault` or another tool reading the same board refuses a status or
  blocker change on it instead of letting the two drift apart.

Three kinds:

- `kaneo`: Kaneo's REST API. Statuses are column slugs (`in-progress`); the
  table may name a column by its name or its slug.
- `command`: one command per verb, for a tracker with a CLI. No code needed:

  ```toml
  [tracker]
  kind = "command"
  id_prefix = "GH-"               # the tracker's ids are bare numbers: 12 <-> GH-12

  [tracker.commands]              # argv lists; run without a shell
  snapshot   = ["mytracker", "list", "--json"]
  create     = ["mytracker", "new", "--title", "{title}", "--body", "{description}", "--status", "{status}"]
  set_status = ["mytracker", "move", "{id}", "{status}"]
  relate     = ["mytracker", "link", "{id}", "{kind}", "{other}"]
  unrelate   = ["mytracker", "unlink", "{id}", "{kind}", "{other}"]
  comment    = ["mytracker", "comment", "{id}", "{text}"]

  [tracker.fields]                # the snapshot's JSON key for each field
  id = "number"
  status = "state"
  created_id = 'Created task (\d+)'   # where `create` prints the new id
  ```

  `snapshot` prints a JSON array of tasks with `id`, `title`, `status`, and
  optionally `description`, `url`, `blockers`, `parent`, `priority`, `created`,
  `updated`. `{kind}` is `blocker` or `parent`, read from `{id}`'s side. A verb
  with no command is refused when something needs it.
- `package.module:Class`: any subclass of `llpm.tracker.Tracker`. It
  implements five methods: `snapshot`, `create`, `set_status`, `relate`,
  `comment`.

## MCP server

`llpm mcp` serves the board to an MCP client over stdio, so an agent session
changes tickets through llpm's rules — intake policy, provenance, the edge
vocabulary, status transitions — instead of writing notes behind its back. Every
tool is one service-layer function, the same ones the CLI and the HTTP API call.

Register it with Claude Code:

```bash
claude mcp add llpm -- llpm mcp        # run from the repo whose board you want
```

or, checked into the repo as `.mcp.json`:

```json
{
  "mcpServers": {
    "llpm": { "command": "llpm", "args": ["mcp"] }
  }
}
```

It needs no optional extra (stdlib + pyyaml), speaks JSON-RPC on stdin/stdout,
and logs to stderr. The board is whichever one the store resolution above finds,
so the server is started in the repo it belongs to.

Fifteen tools: `list_tickets`, `next_tickets`, `get_ticket`, `create_ticket`,
`set_status`, `set_fields`, `set_body`, and the four edge pairs `blocker_add`/`blocker_rm`,
`after_add`/`after_rm`, `waits_add`/`waits_rm`, `serves_add`/`serves_rm`. Each
answers with what its service function returns, and a rule llpm refuses comes
back as a tool error carrying llpm's own message rather than a protocol failure.

**Provenance.** Tickets filed through MCP are `origin: agent` (pass
`origin: "human"` when relaying a request a person made) and therefore land
`draft` unless the board's `[intake] auto_approve` list covers their type (see
"Board settings"; it applies over stdio and HTTP alike).
`created_by` is the caller, resolved in this order: the argument on the call,
then `--created-by` / `LLPM_CREATED_BY`, then the name the client gave in the
MCP handshake. This server never runs git, so `set_status` records only the
commit SHAs you name — the CLI is still what harvests them from a checkout.

**Remotely.** `llpm serve` (the `llpm[api]` extra) mounts the same tools at
`POST /<board>/mcp` over the streamable-HTTP transport — JSON in, JSON out, no
SSE and no server-side session. Because nothing survives the request, an HTTP
caller names `created_by` in the tool arguments, exactly as it does for
`POST /<board>/tickets`.

## Sessions that touched a ticket (`AGENTLOG_URL`)

With `AGENTLOG_URL` naming an agent log index (agentlog: a search index over agent session
transcripts), `llpm show <ID>` adds one block above the body: the sessions that created,
edited or mentioned the ticket, newest first, under its id and every alias.

```
Sessions:  2 in the agent log, newest first (id, last touched, how, title)
  db57f88c  2026-12-29  mentioned  Overnight mini jobs and finished tasks
  1b97dc20  2026-12-29  created,mentioned  Workers on the mini
```

The id is the start of a session id: `agentlog read db57f88c` opens it. llpm stores none of
this. It asks `POST $AGENTLOG_URL/api/touched` once per `show`, with a 2 second limit, and
passes the checkout's root commit so another repo's `TASK-012` is left out. Unset, nothing is
asked or printed; unreachable, one line says so and the ticket prints as usual. Text view
only: `--json`, the HTTP API and MCP are unchanged. `AGENTLOG_CA` names a CA bundle if the
host is privately signed (`SSL_CERT_FILE` works too).

## TLS trust for the vault store (`kind = "mdtree"`)

The homelab serves `*.home.lab` with a certificate signed by a **mkcert** root
CA. Python's stdlib `ssl` (which LLPM uses — no extra deps) does **not** read
the macOS system trust store, so that CA is not trusted out of the box even
though your browser and `curl` accept it. `NODE_EXTRA_CA_CERTS` (exported for
node MCP clients) does nothing for Python.

Without trust configured you'll get a clear, actionable error rather than a
Python traceback. Fix it one of two ways:

**Option A — environment variable (per shell, or make it permanent).** Python's
`ssl` honors `SSL_CERT_FILE` / `SSL_CERT_DIR`:

```bash
export SSL_CERT_FILE="$(mkcert -CAROOT)/rootCA.pem"
```

Add that line to your `~/.zshrc`, right next to `NODE_EXTRA_CA_CERTS`, so every
shell trusts the homelab CA.

**Option B — `ca` key in `.llpm/config.toml` (per repo, no env needed).** Point
the store at the mkcert root CA so the repo works without any per-shell setup:

```toml
[store]
kind = "mdtree"
url  = "https://agent-memory.home.lab"
stem = "myrepo"
ca   = "/Users/you/Library/Application Support/mkcert/rootCA.pem"
```

Get the exact path with `mkcert -CAROOT` (the file is `rootCA.pem` inside that
directory). Relative `ca` paths resolve against the config file's directory and
`~` is expanded. The root CA is also downloadable from https://certs.home.lab.
