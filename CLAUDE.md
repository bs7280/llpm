# LLPM

LLM Project Manager -- a CLI tool for stateless, markdown-based project management designed for LLM multi-agent workflows.

## Quick Start

```bash
uv sync                    # install deps
uv run llpm --help         # see all commands
uv run pytest -x -v        # run tests (1358 tests)
uv sync --extra api        # + fastapi/uvicorn, only needed for `llpm serve`
```

## Project Structure

```
src/llpm/
    __main__.py      # CLI entry point (argparse + dispatch)
    parser.py        # Frontmatter parsing, validation, ticket discovery
    service.py       # Library seam: plain functions over a store, typed errors
    commands.py      # All command implementations (printers over service.py)
    api.py           # FastAPI router over service.py (optional llpm[api] extra)
    mcp.py           # MCP tools over service.py (stdlib; stdio + the api.py mount)
    tracker.py       # Outside-tracker seam: Tracker base, kind="command" (FEAT-017)
    tracker_kaneo.py # kind="kaneo": Kaneo's REST API (stdlib urllib)
    sessions.py      # `show`'s Sessions block: asks the agent log index (AGENTLOG_URL), stdlib
    templates/       # Bundled defaults (copied to project on init)
    skills/          # Bundled Claude skills (installable via `llpm skills`)
tests/
    conftest.py      # docs_root fixture (copies fixtures to tmp_path)
    test_parser.py   # Parser unit tests
    test_commands.py # Command integration tests
    fixtures/docs/   # Realistic interconnected ticket tree for tests
```

## Key Architecture Decisions

- **YAML frontmatter** is the structured data layer; markdown bodies are freeform
- **CLI is the frontmatter gateway** -- use CLI for structured ops, edit bodies directly
- **Derived fields**: `blocked` status and `children` are computed at read time, never stored
- **A board is read ONCE, in one request**: `parser.load_all_tickets` carries `(ref, frontmatter)` and NO bodies -- nothing that walks a whole board ever used them, and on a remote store fetching them was the entire cost. `TicketStore.load_frontmatter` lets a store answer the whole board its cheapest way: `MdTreeStore` uses one `?pattern=<ns>.*&include=frontmatter` listing (the vault's own index -- the endpoint marginalia's board.py has always used), `LocalDirStore` reads the files it would have read anyway. Blockers then resolve from `service.board_index` (`{ID: frontmatter}` of that same load) exactly as children resolve from `children_index`, with a MISS still falling through to the store so an archived blocker doesn't read as 'not found'. A 40-ticket board went 63 requests -> 7 (the rest are cross-board `waits_on` stems), ~25 s -> ~3 s from inside a container where every request pays a fresh DNS + TCP + TLS handshake. Anything that wants a BODY reads that one ticket (`read_ticket` / `store.read`).
- **A store's cache lives inside one service call** (TASK-021) -- `MdTreeStore` caches resolved `waits_on` stems so a board listing reads each distinct target once instead of once per ticket, and `service._begin_read_scope` empties it at the top of `load_board` / `read_ticket` (the two roots every derive path starts from, so the scope never reopens mid-board). Without that boundary the cache was per *process*: `llpm serve` and marginalia's `/api/llpm` mount keep one store per board alive, so a cross-board target's status froze at whatever it was when first read and only a restart unstuck it. The store also drops a cached stem it writes itself (either spelling -- archiving moves the note). `load_frontmatter` and `board_index` never had the problem: both are rebuilt from a fresh read every call.
- **One keep-alive connection per thread** (TASK-015) -- `MdTreeStore` sends every request through `_send` over a `threading.local` `http.client` connection instead of a `urlopen` handshake per call (urllib always sends `Connection: close`). Per *thread*, not per store: `llpm serve` shares one store per board across FastAPI's threadpool. An idle connection the server closed is detected before sending; a request dropped unanswered on a *reused* connection is resent once, on a fresh one never (a create or move could apply twice). `_send` is urlopen-shaped (URL or `Request` in, body out, `HTTPError` on non-2xx) and is the seam the store tests stub; the keep-alive tests run a real localhost server. No proxy support: urllib's `HTTPS_PROXY` handling went with it.
- **Blockers must be real ticket IDs** -- no free-text blockers
- **Edge vocabulary is deliberately small**: `blockers` (hard, intra-board IDs) · `waits_on` (cross-board vault stems; contributes to derived `blocked`; unknown/offline never blocks) · `after` (soft precedence; never blocks) · `serves` (epic/feature → goal-note stems, cross-repo, soft-validated)
- **Templates resolve store-first, then bundled** -- local-dir stores get copies on `init`; vault stores need no seeding (vault `templates.*` notes act as overrides when present)
- **Atomic file creation** (`os.O_EXCL`) prevents ID collisions across parallel agents
- **`set` cannot modify `status`, `blockers`, `serves`, `waits_on`, or `after`** -- use the dedicated `llpm status` / `blocker` / `serves` / `waits` / `after` commands
- **Provenance is system-written**: `origin: human|agent` + `created_by` resolve at create time (flags > `LLPM_ORIGIN`/`LLPM_CREATED_BY` env > inference); `commits: []` is harvested from ticket-ID mentions in the CWD git log at review/complete (plus explicit `--commit`); every mutation stamps `managed_by: llpm`. None of these are settable via `set`.
- **Goal is a frontmatter type, not a place** -- any note anywhere may carry `type: goal`; `llpm goals` type-scans the vault and rolls up progress from `serves:` chains (own + inherited via `parent`) on the current board. Only `status: stamped` goals bind planning; drafts render as proposals. Cross-repo aggregation across every board is out of scope for the CLI (marginalia's 5000-ft view) -- a single `llpm` invocation only ever sees its own board.
- **A board's settings live with the board** (TASK-023) -- on an `mdtree` board they are the frontmatter of the note `repos.<board>.llpm.config` (`store.settings_ref`), on a `dir` board the project's `.llpm/config.toml`. `service.board_settings(store, section)` is the only reader, so the CLI, the HTTP mount and both MCP transports follow the same ones; no caller passes policy in (`create_ticket(auto_approve=None)` asks for itself). Precedence is per whole section: the note, else the local file (`store.local_config`, a path set in `commands._make_store_from_config`; absent on a server with no checkout), else the defaults in `service.BOARD_SETTINGS`. **Adding a section is one entry in that dict**, which also puts it in `llpm config` and `llpm config push`. Nothing is cached -- both sources are re-read per call, because a server outlives an edit (the TASK-021 mistake). Broken YAML/TOML is `Invalid`, never a silent default. `[store]` and `[tracker]` stay in the local file: one says where the board is, the other names a key held on that machine. `push` is an exclusive create, so it can't overwrite a note. The note is not a ticket by the structural rule (no bucket segment), not by a special case.
- **Ticket-intake policy (agent origin only)**: `llpm create` forces `status: draft` unless the ticket's `type` is on the board's `[intake] auto_approve` list (board settings, above). Goal attachment is never enforced at creation -- creation always succeeds; `--serves` (epics/features), a goal-serving `--parent`, and `--triage` (tags `triage`) are optional. `llpm orphans` / `llpm goals` are the pull-based report of agent-created tickets with no goal attachment, gated by the board's `[intake] require_goal` (`off`|`warn`|`enforce`, default `warn`) -- `off` mutes the report for boards that don't track goals, `warn` is informational only, `enforce` is the per-board opt-in for a *future* dispatcher to refuse orphaned agent tickets as ready work ("reconciler refuses to dispatch orphans," never "create fails" -- llpm has no dispatcher yet, so `enforce` only labels the report today). Human-origin tickets are never gated or flagged.
- **Dispatch readiness is a report, never a gate** (TASK-014) -- `parser.dispatch_problems(fm, body, headings)` is the one predicate for "can a worker be handed this?": `no-ac` (`## Acceptance Criteria` for a task / `## Verification` for a feature is missing or still the template's `_placeholder_` hint), `no-effort`, `requires-human` (a finding, not a defect -- a human owns it), `no-tier`. Pure, per-ticket, no store: `llpm lint` reports it, `llpm list --ready` carries it as `problems`, and `llpm next` leaves out the codes the board holds back, so they can't drift. The board's `[dispatch]` settings (`service.dispatch_settings`) name the criteria heading per type (`criteria_heading`, merged over the defaults above) and the codes `next` holds back (`hold_back`, default all but `no-effort`: a missing effort is reported, not disqualifying). `service.lint_tickets` is the board-level half (it needs `load_board` + effective status, which parser can't reach) -- default scope is the effectively-`open` ready set, named IDs override it, `--status all` is the whole board. Exit 0 even when it reports, `--strict` for scripts. Like `llpm orphans` it refuses nothing: `llpm status <ID> open` still succeeds on a flagged ticket, and a hard gate (if ever) belongs on `planned -> open` behind a `[dispatch]` switch. Cost: a board listing carries no bodies, so lint reads the body of each *candidate* and of nothing else.
- **Handoff convention (capture-then-promote, schema enforcement deferred)**: every worker run appends a `## Handoff` section to the ticket body -- `outcome: done|partial|failed`, what shipped, surprises, open questions, proposed follow-ups. Light-tier workers only append (never mutate other sections); heavy tiers may also revise other sections when the work warrants it. Proposed follow-ups are zero-ceremony list entries, not new tickets -- a reconciler/planner later promotes worthy ones to `origin: agent` draft tickets via the ticket-intake policy above. The `llpm-loop` skill (`llpm skills --show llpm-loop`) wraps this plus the full select-claim-work-park cycle for autonomous multi-ticket sessions; its step 1 is `llpm next` (FEAT-009).
- **Ready is a fact; `llpm next` is one ordering over it** (FEAT-009, TASK-027) -- `service.ready_tickets` (`llpm list --ready`, `GET /{repo}/tickets?ready=true`, MCP `list_tickets(ready=true)`) is the facts layer: effective status `open` (so an unresolved `blockers` entry or a blocking `waits_on` stem already excludes it) and not a card. No criteria, effort, tier or `requires_human` rule takes a ticket off it; each entry instead carries `problems` (lint's codes) and `after_satisfied`, which is what a caller needs to order the work itself. `service.next_tickets` is a convenience on top: that list, less tickets with a code in the board's `[dispatch] hold_back`, sorted priority high->low, then `after` (targets all complete/closed first), then ID. Every input to the order is something a planner set; llpm stores what an orchestrator needs and does not orchestrate. `next_report` is the same answer plus `held_back` counts per reason, which the CLI prints when there is nothing to offer. Neither writes anything: claiming is still `llpm status <ID> in-progress`, still not CAS. `type` (one or several comma-separated) and `tier` (equal or untagged) filter both. Cost: one board load, then one body read per ready ticket that passes the filters; a plain listing reads no bodies.
- **Notes below a ticket are never tickets**: a ticket sits exactly one segment below its bucket (`repos.<repo>.llpm.tasks.TASK-001`); anything deeper belongs to that ticket -- the natural home for whatever accumulates around it, one child segment per kind: `…TASK-001.agent-workers.<worker_id>[.<child>…]` (a dispatched worker may spam its subtree freely so the ticket body stays short), `…TASK-001.human-review…`, and whatever kind comes next. llpm neither reads nor writes those notes; it only guarantees they don't leak: `list_tickets` skips them (the vault's fnmatch `*` crosses dots, so bucket globs return them, and listings paginate because they count against the page), `archive` carries them along, `delete` removes them (`TicketStore.subnotes`). The rule is structural -- no segment name is special-cased -- and the local-dir spelling is the dotted filename `<ID>.<…>.md` beside the ticket. The note schema + status semantics live with the reader (marginalia `docs/agent-workers.md`).
- **Service layer is the seam; the CLI, the HTTP API and MCP are all callers** -- `service.py` holds plain functions over a `TicketStore` that return dicts and raise typed errors (`NotFound`/`Invalid`/`Conflict`); `commands.py` renders them as text + exit codes, `api.py` as 404/422/409. Rules and the JSON shape live in exactly one place, so the two surfaces can't drift. FastAPI/uvicorn are the optional `llpm[api]` extra -- core stays pyyaml-only and nothing on the CLI path imports `api.py`, so every command works without them (`llpm serve` says so in one line if they're missing). `llpm serve` mounts the router standalone; marginalia mounts the same `make_router(store_for)` under `/api/llpm` rather than llpm becoming a third deployed service. `repo` is a path parameter, so one process serves every board. The whole FEAT-015 surface is served: reads (TASK-016), `status` (TASK-017), create + PATCH fields (TASK-018) and the four edge pairs -- blockers/after/waits/serves (TASK-019), each `POST`/`DELETE` answering the updated ticket. Provenance inference (`LLPM_ORIGIN`/`LLPM_CREATED_BY`) and commit harvesting stay CLI-side: they read a shell and a checkout the server doesn't have, so an HTTP caller names `created_by`. The `[intake]` policy is the board's and applies over HTTP too (TASK-023).
- **MCP is the agent-facing chokepoint** (FEAT-016) -- `mcp.py` publishes fourteen tools, one per service function (`list_tickets`, `next_tickets`, `get_ticket`, `create_ticket`, `set_status`, `set_fields`, and the four edge pairs), so a harness session that would otherwise write vault notes by hand goes through llpm's rules. Stdlib only (JSON-RPC 2.0 by hand: initialize / tools/list / tools/call / ping), because `llpm mcp` must run on the pyyaml-only install -- `api.py` mounts the same `Session` at `POST /{repo}/mcp` (streamable HTTP, JSON only, no SSE, no server-side session), so `llpm serve` is the remote option and no second server exists. The board is addressed by the transport (CWD for stdio, the path parameter for HTTP), never by a tool argument. A rule llpm refuses comes back as a tool result with `isError` carrying llpm's own sentence, not a JSON-RPC error -- protocol codes are for unknown methods/tools. Results are the service's lean returns, NOT the re-serialized ticket the REST endpoints answer with: over the network that ticket saves a round trip, over MCP it costs a whole-board load for `children` and the next call is free. Identity: stdio takes `--created-by`/`LLPM_CREATED_BY` and falls back to the client's handshake name, and `origin` defaults to `agent` (an MCP client is one); HTTP is stateless, so the caller names `created_by` in the arguments. Commit harvesting stays CLI-only -- this server never runs git, `set_status` takes the SHAs it is given.
- **An outside tracker is a write-through backend, and the board is its mirror** (FEAT-017) -- `.llpm/config.toml` `[tracker]` attaches a `tracker.Tracker` to the store (`store.tracker`, set in `commands._make_store_from_config`); the service layer is its only caller. One owner per field, one direction per field, so there is no merge and no sync engine: the **tracker owns** existence, id, title, status, blockers and parent; **llpm owns** the body, work log, subnotes, tier, effort and tags. A write to a tracker-owned field calls the tracker FIRST and writes the ticket only if it accepted (`service.TrackerRefused`: CLI exit 1 with the tracker's words, HTTP 502); `service.pull` overwrites the mirror's tracker-owned fields from one `snapshot()`, and the first pull is the backfill. The tracker's id IS the llpm id (`DS-12`), so nothing maps ids; `aliases` (from titles, `alias_pattern`) resolve through `service.resolve_id` for boards whose people say `T130`. **The guard is the ticket's own `tracker:` key**, not the process's config: a caller with no tracker attached (`llpm serve --vault`, marginalia's mount) refuses tracker-owned changes on a mirrored ticket rather than forking it from the tracker. **Status follows the tracker only when the tracker moved**: `tracker_status` remembers the raw status seen last, so llpm-only distinctions that share a column (`planned`/`open`, `complete`/`closed`, `awaiting`) survive a pull. A pull never deletes (gone tasks are reported as `missing`) and never guesses (a status the `[tracker.status]` table lacks is a warning and the llpm status is left alone). Vocabulary is config (`[tracker.status]`, `[tracker.status_out]`), transport is five verbs (`snapshot`, `create`, `set_status`, `relate`, `comment`): `kind = "command"` maps each verb to an argv template, `kind = "kaneo"` is a urllib class, `kind = "pkg.mod:Class"` loads any other. MCP tools go through the same service functions, so they write through too; `pull` and `comment` are CLI-only for now.
- **The tracker's cards are people's; the work is llpm's own tickets** (FEAT-018) -- FEAT-017 alone made every new ticket a card, which filled a shared board with agent prose (drone board, 2026-12-14: 122 cards, about 8 written by a person). `[tracker] create` now says whose a new ticket is: `"local"` (the default) makes an ordinary llpm ticket the tracker never hears of, `"tracker"` keeps FEAT-017's card-first create. **The link is `parent`**, not a new field: a local ticket whose parent chain reaches a mirrored ticket is that card's work, so many tickets can serve one card, a feature under a card brings its tasks, and `children` / `list --parent` / marginalia's graph already read it. Ownership stays per ticket (the `tracker:` key), so a local ticket's `parent` is llpm's even when it names a card. `service.is_card` is the one predicate: mirrored, on a board that doesn't create cards (or seen by a process with no tracker, which couldn't claim it anyway) -- `next_tickets` skips cards, `lint_tickets` skips them in a scan and answers `card` for one named on purpose. `service.cards` is the rollup (`unplanned` / `in-flight` / `hand-back` / `handed-back`) and, like `orphans` and `lint`, a report: **nothing moves a card by itself** -- handing back is `llpm status <card> review --awaiting human-verify --note ...`, run by whoever decides the people's ask is met. `service.detach` drops the four tracker keys (aliases stay) to turn an agent-written card into a local ticket without telling the tracker, and `pull` never re-attaches: a ticket with a card's id and no `tracker:` key is reported under `detached` and skipped. `detach` and `cards` are CLI-only for now. A local ticket takes its handle from its title like a card does (`service._local_aliases`, at create and when the title is set; a taken handle is a `Conflict`), and `aliases` is a top-level key of the JSON shape because a local or detached ticket has no `tracker` object to carry it.
- **`gist` is the ticket in one plain sentence** -- what it gets done, the way you'd say it to a person who never read the body: no jargon, no ticket numbers, one line, at most `service.GIST_MAX` (160) characters. Titles written by agents read as labels only their author understands, and a planning chat that only says "TASK-021" leaves the reader to ask; the gist is that answer kept on the ticket, so anything showing a ticket id can show it too (hover, board, chat). Optional so creation never fails for want of one, but encouraged *by the tool, not by each project's CLAUDE.md*: `create_ticket` (CLI, MCP, HTTP) takes `gist`, and a ticket filed without one comes back with a `hint` (`service.GIST_HINT`) that `llpm create` prints as `Hint:` and MCP returns as-is -- every filing agent reads that output, which no amount of CLAUDE.md copies guarantees. It sits on the line after `title:`, set later with `llpm set <ID> gist="..."`, is llpm-owned on a mirrored ticket (the tracker never hears of it), and the one-line listings (`list`, `board`, `backlog`, `next`) print it in place of the title; `show` prints both, `--json` carries both. Not a lint code or a `next` gate: that would strand every existing ticket on every board.
- **Sessions are asked for, never stored** -- with `AGENTLOG_URL` set, `llpm show` (text view only) prints which agent sessions created, edited or mentioned the ticket, read from the agent log index's `POST /api/touched` (`sessions.py`). llpm holds no session data and writes none: the index derives it from transcripts, so there is nothing to keep in step. The ticket is asked for under its id plus every alias, and the CWD repo's root commit goes along so another board's same-numbered ticket is dropped. CLI-side only, like commit harvesting (it needs a shell's environment and a checkout). One request, 2 s limit; unset prints nothing, unreachable prints one line and `show` carries on -- llpm must never depend on the index being up.
- **Worklog convention**: every ticket body carries a `## Worklog` section -- append-only, format `**<date> <agent/session>** -- <text>` -- where working agents jot train-of-thought (hypotheses, dead ends, discovered constraints) as it happens, distinct from the summarizing `## Handoff` appended at park time. See `llpm skills --show llpm-loop` step 4.

## Development

- Python 3.12+, UV for dependency management
- Only external dep: PyYAML
- Tests use fixture data copied to tmp_path per test; mock `commands._today()` for deterministic dates
- `uv run llpm` works immediately during dev (entrypoint defined in pyproject.toml)
- `uv tool install --editable .` makes `llpm` globally available

## CLI Reference

```bash
llpm init                                # set up llpm/tickets/ and llpm/templates/
llpm create <type> "title" [options]     # new ticket (--gist "plain sentence"/--origin/--created-by/--serves/--triage)
llpm list [--status X] [--type X,Y] [--tier X]  # list active tickets
llpm list --ready [--json]               # what could be worked on now, with `problems` and `after_satisfied`
llpm board                               # kanban: blocked/open/in-progress/review
llpm backlog                             # planned + draft tickets
llpm show <ID>                           # full ticket details + body (+ agent sessions that touched it, if AGENTLOG_URL is set)
llpm status <ID> <status> [--commit SHA] [--note TEXT]  # change status (review/complete harvest commits[]; --note = a comment on the tracker's card)
llpm pull [--dry-run] [--json]           # mirror the outside tracker ([tracker] in .llpm/config.toml)
llpm comment <ID> "text"                 # comment on the ticket's card in the outside tracker
llpm cards [--all] [--json]              # each tracker card with the work below it; which to hand back
llpm detach <ID> [...]                   # make mirrored tickets llpm's own (their cards are not touched)
llpm set <ID> field=value [...]          # set simple fields
llpm blocker add <ID> --blocked-by <ID>  # add dependency
llpm blocker rm <ID> --blocked-by <ID>   # remove dependency
llpm blocker list <ID>                   # show blocker details
llpm waits add <ID> --on <stem>          # cross-board dep (full vault stem)
llpm waits rm <ID> --on <stem>           # remove cross-board dep
llpm waits list <ID>                     # cross-board deps + resolution state
llpm after add <ID> --after <ID>         # soft precedence (never blocks)
llpm after rm <ID> --after <ID>          # remove soft precedence
llpm serves add <ID> <goal-stem>         # goal ref on epic/feature
llpm serves rm <ID> <goal-stem>          # remove goal ref
llpm archive <ID> | --all [--yes]        # archive closed tickets
llpm delete <ID> [--yes]                 # delete with relationship cleanup
llpm goals [--json]                      # per-goal rollup from serves: chains; unplanned gaps
llpm orphans [--json]                    # agent-created tickets with no goal attachment
llpm config [--json]                     # the board's settings in force, and where each came from
llpm config push                         # copy the local file's board settings into the board's note (once)
llpm lint [ID ...] [--status X] [--json] [--strict]  # dispatch-readiness: AC, effort, tier
llpm next [--type X,Y] [--tier X] [-n N] [--json]  # one ordering over `list --ready`: priority, after, id
llpm todo --add "text" | --rm <id> | -l | -i  # TODO inbox
llpm mcp [--created-by ID] [--origin X]        # serve the board to an MCP client (stdio)
llpm serve [--host] [--port] [--vault URL]     # HTTP API + POST /<board>/mcp (llpm[api] extra)
llpm skills [--show <name>] [--install <name>] # bundled Claude skills
llpm help [--verbose]                    # full CLI reference
```

## Where Settings Live

Board settings (`[intake]`, `[dispatch]`): the note `repos.<board>.llpm.config` on a vault board, `.llpm/config.toml`
on a local-dir board or where the note lacks the section. `[store]` and `[tracker]`: always the local
file. `llpm config` prints what is in force.

## Docs Root Resolution

`--docs-root` flag > `LLPM_DOCS_ROOT` env var > `.llpm/config.toml` pointer > `./llpm/` default

**This repo dogfoods the vault store**: its own board lives at `repos.llpm.llpm.*` in the
agent-memory vault (`.llpm/config.toml` → kind=mdtree). There is no local `llpm/` dir; run
`llpm board` from the repo root to see it.

## Claude Skills

LLPM ships with bundled Claude skills for common workflows:

- **llpm-init** -- Guides initial project setup: creates ticket structure, helps create initial tickets, and adds LLPM configuration (including agent role definitions) to the project's CLAUDE.md. Run `llpm skills --show llpm-init` to preview or `llpm skills --install llpm-init` to install as a slash command.
- **llpm-pm** -- Project Manager role: triages TODOs, creates epics/features, sets priorities and dependencies, reviews board state with the user.
- **llpm-planner** -- Planner role: researches the codebase, writes detailed specs for draft tickets, breaks features into tasks, surfaces open questions, marks tickets `planned`/`open` when ready.
- **llpm-worker** -- Worker role: claims open tickets, implements code, runs tests, commits, marks tickets `review` or `complete`. Pushes back unclear specs.
- **llpm-loop** -- Autonomous multi-ticket worker cycle: select next ready ticket -> claim -> work -> jot progress -> append `## Handoff` -> park (`review`, optionally `--awaiting`) -> repeat until the queue is dry or blocked. Wraps llpm-worker's single-ticket discipline in the rails needed for unattended looping; documents (doesn't fix) the claim-isn't-CAS race.
- **llpm-migrate-fd** -- Migrates from the old FD (Feature Design) system to LLPM frontmatter format.

List all available skills with `llpm skills`.
