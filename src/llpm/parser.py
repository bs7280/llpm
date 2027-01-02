"""Frontmatter parsing, validation, and ticket discovery for LLPM."""

from __future__ import annotations

import datetime
import os
import re
from pathlib import Path

import yaml


# -- Constants --

VALID_STATUSES = {"draft", "planned", "open", "in-progress", "review", "complete", "closed", "deferred"}
RESOLVED_STATUSES = {"complete", "closed"}
# Statuses that blockers can no longer override: a complete/closed/deferred
# ticket keeps its stored status however its blockers resolve.
TERMINAL_STATUSES = {"complete", "closed", "deferred"}
VALID_PRIORITIES = {"low", "medium", "high"}
VALID_EFFORTS = {"trivial", "small", "medium", "large", "xlarge"}
VALID_MODEL_TIERS = {"heavy", "standard", "light"}
VALID_ORIGINS = {"human", "agent"}

# awaiting: — review-queue discriminator (FEAT-012). Only meaningful on
# status: review; who/what unsticks the ticket, not a new status. Absent
# means "awaiting reviewer" (the default) -- "reviewer" is only ever written
# explicitly, never inferred.
VALID_AWAITING = {"reviewer", "push", "deploy", "human-verify", "human-answer"}

CORE_FIELDS = {"id", "type", "title", "status", "priority", "parent", "blockers", "created", "updated", "completed", "tags"}

# Ticket types that may carry `serves:` goal references (goal is a frontmatter
# type, not a place -- refs are full vault stems, cross-repo by design)
SERVES_TYPES = {"epic", "feature"}

# Built-in type -> ID prefix mapping
TYPE_PREFIXES = {
    "epic": "EPIC",
    "feature": "FEAT",
    "task": "TASK",
    "research": "RESEARCH",
}

# Regex to match ticket ID patterns like FEAT-001, TASK-012, BUG-001
TICKET_ID_RE = re.compile(r"^([A-Z]+)-(\d{3,})$")


# -- Frontmatter Parsing --

def _normalize_value(value):
    """Normalize PyYAML quirks: datetime.date -> str."""
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


def parse_text(text: str, source="<text>") -> tuple[dict, str]:
    """Parse markdown text with YAML frontmatter.

    Returns (frontmatter_dict, body_str). Raises ValueError on malformed input.
    ``source`` appears in error messages only.
    """
    if not text.startswith("---"):
        raise ValueError(f"No frontmatter found in {source}")

    parts = text.split("---", 2)
    if len(parts) < 3:
        raise ValueError(f"Unterminated frontmatter in {source}")

    # parts[0] is empty (before first ---), parts[1] is YAML, parts[2] is body
    raw_yaml = parts[1]
    body = parts[2]
    if body.startswith("\n"):
        body = body[1:]

    data = yaml.safe_load(raw_yaml)
    if not isinstance(data, dict):
        raise ValueError(f"Frontmatter is not a mapping in {source}")

    # Normalize dates
    for key, value in data.items():
        data[key] = _normalize_value(value)

    return data, body


def parse_document(path: Path) -> tuple[dict, str]:
    """Parse a markdown file with YAML frontmatter.

    Returns (frontmatter_dict, body_str). Raises ValueError on malformed input.
    """
    text = path.read_text(encoding="utf-8")
    return parse_text(text, source=path)


def serialize_document(frontmatter: dict, body: str) -> str:
    """Serialize frontmatter + body to markdown text."""
    yaml_str = yaml.safe_dump(frontmatter, sort_keys=False, default_flow_style=False, allow_unicode=True)
    return f"---\n{yaml_str}---\n{body}"


def write_document(path: Path, frontmatter: dict, body: str) -> None:
    """Write a markdown file with YAML frontmatter."""
    path.write_text(serialize_document(frontmatter, body), encoding="utf-8")


# -- Validation --

def validate_frontmatter(data: dict) -> list[str]:
    """Validate frontmatter fields. Returns list of error messages (empty = valid)."""
    errors = []

    # Check required core fields
    for field in CORE_FIELDS:
        if field not in data:
            errors.append(f"Missing required field: '{field}'")

    if errors:
        return errors  # Can't validate further without required fields

    # Validate enum fields
    if data["status"] not in VALID_STATUSES:
        errors.append(f"Invalid status: '{data['status']}'. Must be one of: {', '.join(sorted(VALID_STATUSES))}")

    if data["priority"] not in VALID_PRIORITIES:
        errors.append(f"Invalid priority: '{data['priority']}'. Must be one of: {', '.join(sorted(VALID_PRIORITIES))}")

    # Effort is optional -- validate only if present and non-null
    effort = data.get("effort")
    if effort is not None and effort not in VALID_EFFORTS:
        errors.append(f"Invalid effort: '{effort}'. Must be one of: {', '.join(sorted(VALID_EFFORTS))}")

    # model_tier is optional -- validate only if present and non-null
    model_tier = data.get("model_tier")
    if model_tier is not None and model_tier not in VALID_MODEL_TIERS:
        errors.append(f"Invalid model_tier: '{model_tier}'. Must be one of: {', '.join(sorted(VALID_MODEL_TIERS))}")

    # origin (provenance) is optional -- validate only if present and non-null
    origin = data.get("origin")
    if origin is not None and origin not in VALID_ORIGINS:
        errors.append(f"Invalid origin: '{origin}'. Must be one of: {', '.join(sorted(VALID_ORIGINS))}")

    # gist (one plain sentence) is optional -- a string when present
    gist = data.get("gist")
    if gist is not None and not isinstance(gist, str):
        errors.append(f"Field 'gist' must be a string, got {type(gist).__name__}")

    # Validate ID prefix matches type
    ticket_id = data["id"]
    ticket_type = data["type"]
    expected_prefix = _prefix_for_type(ticket_type)
    if expected_prefix and not ticket_id.startswith(expected_prefix + "-"):
        errors.append(f"ID '{ticket_id}' does not match type '{ticket_type}' (expected prefix '{expected_prefix}-')")

    # Validate list fields are lists
    for field in ("blockers", "tags", "serves", "waits_on", "after", "commits"):
        val = data.get(field)
        if val is not None and not isinstance(val, list):
            errors.append(f"Field '{field}' must be a list, got {type(val).__name__}")

    return errors


def _prefix_for_type(ticket_type: str) -> str:
    """Get the ID prefix for a ticket type. Falls back to uppercase type name."""
    return TYPE_PREFIXES.get(ticket_type, ticket_type.upper())


# -- Ticket Discovery --
#
# These functions accept either a docs_root Path (wrapped in a LocalDirStore)
# or a TicketStore instance. Every read bottoms out in store methods so that
# alternative store implementations see all traffic.

def _as_store(source):
    """Coerce a docs_root path into a LocalDirStore; pass stores through."""
    if isinstance(source, (str, os.PathLike)):
        from .store import LocalDirStore
        return LocalDirStore(Path(source))
    return source


def find_tickets(docs_root: Path, include_archive: bool = True) -> list[Path]:
    """Find all ticket markdown files under docs_root/tickets/."""
    return _as_store(docs_root).list_tickets(include_archive=include_archive)


def find_tickets_active(docs_root: Path) -> list[Path]:
    """Find only non-archived ticket files."""
    return find_tickets(docs_root, include_archive=False)


def find_ticket_by_id(docs_root: Path, ticket_id: str) -> Path | None:
    """Find a ticket file by its ID (case-insensitive prefix match on filename)."""
    upper_id = ticket_id.upper()
    for path in find_tickets(docs_root, include_archive=True):
        if path.name.upper().startswith(upper_id):
            return path
    return None


def load_all_tickets(docs_root: Path, include_archive: bool = True) -> list[tuple[Path, dict]]:
    """Every ticket as ``(ref, frontmatter)``, skipping ones that fail to parse.

    NO BODIES, deliberately: nothing that walks a whole board has ever used
    them -- board views, listings, rollups and orphan reports all read
    frontmatter -- and on a remote store fetching them was the entire cost of
    a board load (one HTTP round trip per ticket, thrown away). A store that
    implements ``load_frontmatter`` answers the whole board in one request;
    the rest fall back to the per-ref walk, minus the bodies. Callers that
    want a body read that one ticket (``read_ticket`` / ``store.read``).
    """
    store = _as_store(docs_root)
    bulk = getattr(store, "load_frontmatter", None)
    if bulk is not None:
        return [(ref, fm) for ref, fm in bulk(include_archive=include_archive)]

    results = []
    for ref in store.list_tickets(include_archive=include_archive):
        try:
            fm, _body = store.read_ref(ref)
            results.append((ref, fm))
        except (ValueError, yaml.YAMLError):
            continue
    return results


def get_subnotes(docs_root: Path, ref: Path) -> list[str]:
    """Notes hanging below a ticket (``<ID>.agent-workers.…``, and any other
    child kind). Degrades to ``[]`` for a store predating the ``subnotes`` protocol method."""
    fn = getattr(_as_store(docs_root), "subnotes", None)
    if fn is None:
        return []
    return fn(ref)


# -- ID Generation --

def next_id(docs_root: Path, ticket_type: str) -> str:
    """Generate the next ticket ID for the given type.

    Scans all tickets (including archive) to find the highest existing number,
    then returns the next one. Zero-pads to 3 digits.

    Stays client-side (scan-for-max) so it works identically against any store.
    """
    prefix = _prefix_for_type(ticket_type)
    max_num = 0

    for path in find_tickets(docs_root, include_archive=True):
        name = path.stem.upper()
        if name.startswith(prefix + "-"):
            # Extract the number part (between prefix- and first _)
            rest = name[len(prefix) + 1:]
            num_str = rest.split("_")[0]
            try:
                num = int(num_str)
                max_num = max(max_num, num)
            except ValueError:
                continue

    return f"{prefix}-{max_num + 1:03d}"


# -- Blocker Resolution --

def is_blocked(docs_root: Path, frontmatter: dict) -> bool:
    """Check if a ticket has any unresolved blockers or cross-board waits."""
    store = _as_store(docs_root)

    for blocker_id in frontmatter.get("blockers") or []:
        try:
            found = store.read(blocker_id)
        except (ValueError, yaml.YAMLError):
            return True
        if found is None:
            # Dangling reference -- treat as blocking (shouldn't happen with validation)
            return True
        _, fm, _ = found
        if fm.get("status") not in RESOLVED_STATUSES:
            return True

    if any(d["blocking"] for d in get_waits_on_details(store, frontmatter)):
        return True

    return False


def get_blocker_details(
    docs_root: Path, frontmatter: dict, by_id: dict[str, dict] | None = None
) -> list[dict]:
    """Get detailed info about each blocker on a ticket.

    ``by_id`` is an already-loaded ``{ID: frontmatter}`` map of the board
    (``service.board_index``) -- the same trick as ``children_index``: blockers
    are intra-board IDs, so a caller that has just loaded the whole board can
    answer from it instead of paying ``store.read`` per blocker, which on the
    vault store is an HTTP round trip (or several -- ``read`` tries each type
    bucket in turn). A MISS still falls through to the store, so an archived
    blocker -- which an active-only board map doesn't carry -- resolves as it
    always did rather than reading as 'not found'.
    """
    blockers = frontmatter.get("blockers") or []
    details = []

    store = _as_store(docs_root)
    for blocker_id in blockers:
        hit = (by_id or {}).get(str(blocker_id).upper())
        if hit is not None:
            details.append({
                "id": hit.get("id", blocker_id),
                "status": hit.get("status", "unknown"),
                "title": hit.get("title", "???"),
                "resolved": hit.get("status") in RESOLVED_STATUSES,
            })
            continue
        try:
            found = store.read(blocker_id)
        except (ValueError, yaml.YAMLError):
            details.append({
                "id": blocker_id,
                "status": "parse error",
                "title": "???",
                "resolved": False,
            })
            continue

        if found is None:
            details.append({
                "id": blocker_id,
                "status": "not found",
                "title": "???",
                "resolved": False,
            })
            continue

        _, fm, _ = found
        details.append({
            "id": fm.get("id", blocker_id),
            "status": fm.get("status", "unknown"),
            "title": fm.get("title", "???"),
            "resolved": fm.get("status") in RESOLVED_STATUSES,
        })

    return details


def _read_foreign(store, stem: str) -> tuple[str, dict | None]:
    """Resolve a foreign vault stem via the store. Stores that predate the
    ``read_foreign`` protocol method degrade to 'unavailable'."""
    fn = getattr(store, "read_foreign", None)
    if fn is None:
        return ("unavailable", None)
    return fn(stem)


def get_waits_on_details(docs_root: Path, frontmatter: dict) -> list[dict]:
    """Resolve each cross-board ``waits_on`` stem to its current state.

    States: 'ok' (target read; status/resolved meaningful), 'missing'
    (definitive miss -> blocking, mirrors dangling intra-board blockers),
    'error' (target unparseable -> blocking), 'unavailable' (store cannot
    resolve foreign stems or vault unreachable -> NOT blocking, so local-dir
    and offline use degrades gracefully instead of freezing the board).
    """
    waits = frontmatter.get("waits_on") or []
    if not waits:
        return []

    store = _as_store(docs_root)
    details = []
    for stem in waits:
        state, fm = _read_foreign(store, stem)
        status = fm.get("status") if fm else None
        resolved = state == "ok" and status in RESOLVED_STATUSES
        details.append({
            "stem": stem,
            "state": state,
            "status": status,
            "resolved": resolved,
            "blocking": state in ("missing", "error") or (state == "ok" and not resolved),
        })
    return details


def effective_status(docs_root: Path, frontmatter: dict) -> str:
    """Return the effective status, accounting for blockers.

    If the ticket has unresolved blockers and isn't in a terminal state,
    returns 'blocked' instead of the stored status.
    """
    stored = frontmatter.get("status", "draft")
    # Don't override terminal/deferred states
    if stored in TERMINAL_STATUSES:
        return stored
    if is_blocked(docs_root, frontmatter):
        return "blocked"
    return stored


# -- Derived Relationships --

def get_children(docs_root: Path, ticket_id: str) -> list[dict]:
    """Find all tickets that have parent == ticket_id. Derived at read time."""
    upper_id = ticket_id.upper()
    children = []
    for path, fm in load_all_tickets(docs_root, include_archive=False):
        parent = fm.get("parent")
        if parent and parent.upper() == upper_id:
            children.append({
                "id": fm.get("id"),
                "type": fm.get("type"),
                "title": fm.get("title"),
                "status": fm.get("status"),
            })
    return children


# -- Goals rollup (FEAT-008) --

def get_goal_notes(docs_root: Path) -> list[tuple[str, dict]]:
    """Vault-wide scan for ``type: goal`` notes -- goal is a type, not a
    place. Degrades to ``[]`` for stores that can't scan (a local dir with
    no vault, or a store predating the ``scan_by_type`` protocol method)."""
    store = _as_store(docs_root)
    fn = getattr(store, "scan_by_type", None)
    if fn is None:
        return []
    return fn("goal")


def _goal_stems_served(frontmatter: dict, by_id: dict[str, dict]) -> set[str]:
    """Every goal stem a ticket serves: its own ``serves`` plus every
    ancestor's (only epics/features carry `serves`; tasks/research inherit
    it by walking the `parent` chain up)."""
    stems = set(frontmatter.get("serves") or [])
    seen: set[str] = set()
    parent_id = frontmatter.get("parent")
    while parent_id:
        key = parent_id.upper()
        if key in seen:
            break  # guard against a parent cycle
        seen.add(key)
        parent_fm = by_id.get(key)
        if parent_fm is None:
            break
        stems.update(parent_fm.get("serves") or [])
        parent_id = parent_fm.get("parent")
    return stems


def get_goal_rollup(docs_root: Path) -> list[dict]:
    """Roll up per-goal progress from ``serves:`` chains, on this board.

    Scans the vault for ``type: goal`` notes, then for each gathers every
    ticket on *this* board that serves it -- directly (`serves:`) or via its
    parent chain (a task inherits the goals its epic/feature ancestor
    serves). Cross-repo aggregation across every board is marginalia's job
    (the 5000-ft rollup view); a single `llpm` invocation only sees its own
    board, so this stays board-scoped by construction.

    Only ``status: stamped`` goals bind planning (``goal["stamped"]``);
    drafts render as proposals and are never flagged as a gap.
    ``unplanned_gap`` is true for a stamped goal with no serving tickets, or
    with serving tickets but none open/in-progress/review and not all of
    them done -- i.e. nothing left for an agent to pick up and the goal
    isn't actually achieved either, the trigger for a planning session with
    Ben rather than agents freelancing. A goal whose serving tickets are all
    complete/closed is NOT a gap -- that's the goal achieved, not stuck.
    """
    store = _as_store(docs_root)
    goal_notes = get_goal_notes(store)
    tickets = load_all_tickets(store, include_archive=True)
    by_id = {fm["id"].upper(): fm for _, fm in tickets if fm.get("id")}

    rollup = []
    for goal_stem, goal_fm in goal_notes:
        serving = [
            (fm, effective_status(store, fm))
            for _, fm in tickets
            if goal_stem in _goal_stems_served(fm, by_id)
        ]
        serving.sort(key=lambda item: item[0].get("id") or "")

        counts: dict[str, int] = {}
        for _, status in serving:
            counts[status] = counts.get(status, 0) + 1

        total = len(serving)
        done = counts.get("complete", 0) + counts.get("closed", 0)
        workable = counts.get("open", 0) + counts.get("in-progress", 0) + counts.get("review", 0)
        stamped = goal_fm.get("status") == "stamped"

        rollup.append({
            "stem": goal_stem,
            "title": goal_fm.get("title"),
            "status": goal_fm.get("status"),
            "stamped": stamped,
            "serving": [
                {"id": fm["id"], "type": fm.get("type"), "status": status}
                for fm, status in serving
            ],
            "counts": counts,
            "total": total,
            "done": done,
            "pct_done": round(100 * done / total) if total else 0,
            "unplanned_gap": stamped and (total == 0 or (workable == 0 and done < total)),
        })

    rollup.sort(key=lambda g: (not g["stamped"], g["stem"]))
    return rollup


# -- Orphan report (FEAT-011) --

def get_orphans(docs_root: Path) -> list[dict]:
    """Agent-created tickets (``origin: agent``, FEAT-007) that attach to no
    goal -- neither their own ``serves`` nor any ancestor's -- and aren't
    tagged ``triage`` (the explicit escape hatch from ``llpm create
    --triage``).

    ``llpm create`` gates this at creation time, but the graph can drift
    afterward -- an ancestor's ``serves`` edge removed via ``llpm serves
    rm``, or a re-parent -- orphaning a ticket that was valid when it was
    made. This is the standing report for that drift, per the FEAT-011
    intake policy. Scoped to active tickets and to ``origin: agent`` only,
    matching the policy's own scope (human-authored tickets were never
    gated, so flagging them here would just be noise).
    """
    store = _as_store(docs_root)
    tickets = load_all_tickets(store, include_archive=False)
    by_id = {fm["id"].upper(): fm for _, fm in tickets if fm.get("id")}

    orphans = []
    for _, fm in tickets:
        if fm.get("origin") != "agent":
            continue
        if "triage" in (fm.get("tags") or []):
            continue
        if _goal_stems_served(fm, by_id):
            continue
        orphans.append({
            "id": fm.get("id"),
            "type": fm.get("type"),
            "title": fm.get("title"),
            "status": fm.get("status"),
            "parent": fm.get("parent"),
            "created_by": fm.get("created_by"),
        })

    orphans.sort(key=lambda o: o["id"] or "")
    return orphans


# -- Dispatch readiness (TASK-014) --
#
# One predicate, two callers: `llpm lint` reports it and `llpm next` (FEAT-009)
# filters the ready set on it being empty. It is deliberately a *pure* function
# of one ticket's `(frontmatter, body)` -- no store, no board -- so neither
# caller can grow its own notion of "dispatchable".

# The body section a ticket type states its done-condition in. A type absent
# from this map is not judged on one: an epic's Scope and a research note's
# Conclusion are not criteria a worker implements against, so inventing a
# heading for them would only manufacture findings. A board may name its own
# headings (`[dispatch] criteria_heading`, TASK-027); these are the defaults.
DISPATCH_CRITERIA_HEADING = {
    "task": "Acceptance Criteria",
    "feature": "Verification",
}

# Every code `dispatch_problems` can report, in the order it reports them,
# with the line `llpm lint` prints as its legend. The dict IS the vocabulary --
# a new code is added here and nowhere else.
DISPATCH_PROBLEMS = {
    # Added by the service, which knows the board: this function sees one ticket.
    "card": "a person's card in the outside tracker, not a work ticket -- the work is the tickets below it",
    "open-children": "has tickets below it that are not finished -- the work is those, not this one",
    "no-ac": "no section saying what proves the work (by default: acceptance criteria for a task, verification for a feature) -- still the template placeholder, or missing",
    "no-effort": "effort is unset -- nothing says how big the run is",
    "requires-human": "requires_human: true -- not dispatchable by design; surface it, don't claim it",
    "no-tier": "model and model_tier are both unset -- nothing says what to run it on",
    # Added by the service too, which knows what the board declares (TASK-026).
    "undeclared-field": "carries a key that is neither llpm's nor declared in the [fields] section of the board's settings, so nothing shows it -- declare it, or take it off the ticket",
}

# The codes that keep a ticket out of `llpm next` unless the board's
# `[dispatch] hold_back` says otherwise. A missing effort is only reported.
DISPATCH_HOLD_BACK = ("open-children", "no-ac", "requires-human", "no-tier")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
# A bullet, a checkbox bullet, or an ordered-list marker -- stripped before a
# line is judged, so `- [ ] _Criterion 1_` reads as the hint it is.
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
# `_like this_` / `*like this*` -- the italic hint every bundled template uses
# for "fill me in". `**bold**` is real prose, hence the lookahead.
_HINT_RE = re.compile(r"^(?:_.+_|\*(?!\*).+\*)$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def section_body(body: str, heading: str) -> str | None:
    """The text under ``## <heading>``, or None when there is no such section.

    Matched case-insensitively on the heading text at any depth, and ended by
    the next heading at that depth or shallower -- so ``###`` subsections stay
    inside. Fenced code blocks are skipped, because a ``# comment`` inside one
    is not a heading and truncating a section on it would fake an empty one.
    """
    want = heading.strip().lower()
    lines: list[str] = []
    level: int | None = None
    fenced = False

    for line in (body or "").splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            match = _HEADING_RE.match(line)
            if match:
                depth = len(match.group(1))
                if level is None:
                    if match.group(2).strip().lower() == want:
                        level = depth
                    continue
                if depth <= level:
                    break
                lines.append(line)
                continue
        if level is not None:
            lines.append(line)

    return None if level is None else "\n".join(lines)


def is_placeholder(text: str) -> bool:
    """True when a section holds nothing a worker could act on.

    Empty, or every line is still a template hint: ``_Criterion 1_``,
    ``- [ ] _Criterion 2_``, ``1. _How to verify this works_``. HTML comments
    (the Worklog's own instructions are one) never count as content. One real
    bullet is enough to make the section real -- this is a dispatch check, not
    a quality review.
    """
    text = _HTML_COMMENT_RE.sub("", text or "")
    for raw in text.splitlines():
        line = _LIST_MARKER_RE.sub("", raw).strip()
        if not line or _HINT_RE.match(line):
            continue
        return False
    return True


def dispatch_problems(
    frontmatter: dict, body: str | None, headings: dict[str, str] | None = None
) -> list[str]:
    """Why this ticket is not ready to hand to a worker, as codes.

    The codes come out in ``DISPATCH_PROBLEMS`` order, so the same ticket
    always reports the same list. ``llpm lint`` prints it, ``llpm list --ready``
    carries it, and ``llpm next`` leaves out a ticket with a code the board
    holds back. ``headings`` maps a ticket type to the heading its criteria
    live under (``service.dispatch_settings``); None is llpm's own.

    Judgement, not a validator: every input it reads is already stored and
    already valid frontmatter. ``requires-human`` in particular is a finding,
    not a defect -- it says a human owns this one.
    """
    problems = []

    headings = DISPATCH_CRITERIA_HEADING if headings is None else headings
    heading = headings.get(frontmatter.get("type"))
    if heading is not None:
        section = section_body(body or "", heading)
        if section is None or is_placeholder(section):
            problems.append("no-ac")

    if frontmatter.get("effort") in (None, ""):
        problems.append("no-effort")

    if frontmatter.get("requires_human"):
        problems.append("requires-human")

    # Naming the model outright is enough; the tier is then optional (TASK-032).
    if all(frontmatter.get(key) in (None, "") for key in ("model", "model_tier")):
        problems.append("no-tier")

    return problems
