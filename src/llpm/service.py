"""Library surface for llpm: plain functions over a ``TicketStore``.

Everything llpm does to ticket data that isn't *printing* lives here, so the
CLI (``commands.py``) and the HTTP API (``api.py``) cannot drift -- both are
thin callers of the same functions. Service functions never print and never
``sys.exit``: they return plain dicts and raise the typed errors below, which
each caller renders in its own idiom (``Error: …`` + exit 1 for the CLI,
404/422/409 for the API).

FEAT-015 landed this in slices: TASK-016 the read side, TASK-017 ``set_status``,
TASK-018 ``create_ticket``/``set_fields``, TASK-019 the four edge pairs. Every
``cmd_*`` that touches ticket data is now a printer over one of these.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from datetime import date
from importlib import resources as importlib_resources
from pathlib import Path

import yaml

from . import parser
from . import tracker as tracker_mod
from .store import TicketStore


# -- Typed errors ------------------------------------------------------------
#
# One class per HTTP status the router needs, so api.py maps outcomes without
# knowing anything about llpm's rules.

class ServiceError(Exception):
    """Base class for every failure the service reports to its callers."""


class NotFound(ServiceError):
    """No ticket (or board) with that id. -> 404."""


class Invalid(ServiceError):
    """A well-formed request that llpm's own rules reject. -> 422.

    The message is llpm's existing wording, so the CLI and the API say the
    same thing about the same mistake.
    """


class Conflict(ServiceError):
    """The store refused a write because the note moved underneath us. -> 409.

    Nothing raises this yet: no store has a write precondition. ``LocalDirStore``
    writes the file and ``MdTreeStore`` PUTs the note, both unconditionally, so
    concurrent writes to one ticket are last-writer-wins. The class and the 409
    mapping exist so that when a precondition (an ETag / ``If-Match`` on the
    vault's PUT) arrives, it becomes a store-level change and callers need no
    edit. See TASK-017's handoff.
    """


class TrackerRefused(ServiceError):
    """The board's outside tracker refused a change, or could not be reached.
    -> 502. Raised BEFORE anything is written: a tracker-owned change reaches
    the mirror only once the tracker has accepted it (FEAT-017)."""


# -- Outside trackers (FEAT-017) ---------------------------------------------
#
# A board may mirror someone else's tracker (see ``tracker.py``). The tracker
# rides on the store (``store.tracker``), put there by whoever built the store
# from a ``.llpm/config.toml`` that has a ``[tracker]`` table. A process built
# without that config -- ``llpm serve --vault``, marginalia's mount -- has no
# tracker, and the ticket's own ``tracker:`` key is what stops it from changing
# a tracker-owned field behind the tracker's back.

def tracker_of(store: TicketStore):
    """The board's tracker, or None for a plain llpm board."""
    return getattr(store, "tracker", None)


def is_card(store: TicketStore, ticket: dict) -> bool:
    """True for a person's card rather than a work ticket (FEAT-018): a ticket
    mirrored from an outside tracker, on a board whose own tickets are llpm's
    (``[tracker] create = "local"``, the default). Takes frontmatter or a
    serialized ticket.

    A process with no tracker attached answers True for every mirrored ticket:
    it cannot change one's status (``_owning_tracker``), so it has no business
    handing one out as work either."""
    if not ticket.get("tracker"):
        return False
    tracker = tracker_of(store)
    return tracker is None or not tracker.creates_cards


def _local_aliases(store: TicketStore, title: str, own_id: str | None = None) -> list[str]:
    """The handles one of llpm's own tickets takes from its title, on a board
    whose cards answer to a number there (``[tracker] alias_pattern``): a
    ticket titled "T301 wind" answers to T301, as a card would. Empty on a
    board with no tracker. A handle another ticket already answers to is
    refused, so a handle never becomes ambiguous by accident."""
    tracker = tracker_of(store)
    if tracker is None:
        return []
    aliases = tracker.aliases_for(title)
    for alias in aliases:
        owner = resolve_id(store, alias)
        if owner.upper() != (own_id or "").upper() and store.exists(owner):
            raise Conflict(
                f"'{alias}' already names ticket {owner}. Give this one another number."
            )
    return aliases


def _owning_tracker(store: TicketStore, fm: dict, what: str):
    """The tracker that owns ``what`` on this ticket: None for a ticket that
    isn't mirrored, the board's tracker for one that is, and ``Invalid`` when
    the ticket is mirrored but this process can't reach its tracker."""
    kind = fm.get("tracker")
    if not kind:
        return None
    tracker = tracker_of(store)
    if tracker is None or tracker.kind != kind:
        raise Invalid(
            f"Ticket {fm['id']} is mirrored from the '{kind}' tracker, which owns {what}, "
            f"and this llpm has no [tracker] of that kind configured. Change it in the "
            f"tracker (then 'llpm pull'), or run llpm from the repo's checkout."
        )
    return tracker


def _tracker_call(fn, *args, **kwargs):
    """Run one tracker verb; a refusal becomes ``TrackerRefused``."""
    try:
        return fn(*args, **kwargs)
    except tracker_mod.TrackerError as e:
        raise TrackerRefused(f"{e} -- nothing was changed.") from e


def resolve_id(store: TicketStore, ticket_id: str) -> str:
    """A ticket id as the store spells it. An id the store doesn't have is
    looked up among the ``aliases`` mirrored tickets carry (a card whose title
    starts "T130" answers to T130). Unknown ids come back unchanged, so the
    caller's own not-found wording still applies."""
    if store.read(ticket_id) is not None:
        return ticket_id
    wanted = ticket_id.strip().upper()
    hits = sorted({
        str(fm["id"]) for _ref, fm in parser.load_all_tickets(store, include_archive=True)
        if wanted in {str(a).upper() for a in (fm.get("aliases") or [])}
    })
    if len(hits) > 1:
        raise Invalid(f"'{ticket_id}' is an alias of more than one ticket: {', '.join(hits)}.")
    return hits[0] if hits else ticket_id


# -- Board settings (TASK-023) ------------------------------------------------
#
# A board's settings live with the board: a note beside its tickets on a vault
# board (``store.settings_ref``), whose frontmatter is the sections below. The
# project's ``.llpm/config.toml`` (``store.local_config``, a path put there by
# whoever built the store from a checkout) is the fallback, and on a local-dir
# board the only source. ``[store]`` and ``[tracker]`` stay in the local file:
# they say where the board is and name a key held on that machine.
#
# Every section a board may set, with each setting's default. Adding a section
# is adding an entry here and reading it with ``board_settings``.
BOARD_SETTINGS: dict[str, dict] = {
    "intake": {"auto_approve": [], "require_goal": "warn"},
    "dispatch": {
        "criteria_heading": parser.DISPATCH_CRITERIA_HEADING,
        "hold_back": list(parser.DISPATCH_HOLD_BACK),
    },
    # The board's own fields (TASK-026): every key is a name the board chose,
    # so there is nothing to default. Read with ``declared_fields``.
    "fields": {},
}


def _in_force(section: str, key: str, found: dict):
    """A setting's value: the board's, else the default. One whose default is
    a table is filled in key by key, so naming a task's heading leaves a
    feature's alone."""
    default = BOARD_SETTINGS[section].get(key)
    value = found.get(key, default)
    if isinstance(default, dict) and isinstance(value, dict):
        return {**default, **value}
    return value


def _settings_sections(data: dict, where: str) -> dict[str, dict]:
    """The board sections of a parsed settings source. An empty key
    (``intake:`` with nothing under it) counts as absent."""
    sections = {}
    for name in BOARD_SETTINGS:
        section = data.get(name)
        if section is None:
            continue
        if not isinstance(section, dict):
            raise Invalid(f"'{name}' in {where} must be a table of settings, got {section!r}.")
        sections[name] = section
    return sections


def _note_settings(store: TicketStore) -> dict[str, dict] | None:
    """The settings note's sections, or None when the board has no note."""
    ref = getattr(store, "settings_ref", None)
    text = store.read_settings() if ref else None
    if text is None:
        return None
    try:
        data, _body = parser.parse_text(text, source=ref)
    except (ValueError, yaml.YAMLError) as e:
        # Loud, like a broken config.toml: running on without the board's
        # policy is worse than stopping.
        raise Invalid(f"Could not read the board's settings note {ref}: {e}") from e
    return _settings_sections(data, ref)


def _local_settings(store: TicketStore) -> dict[str, dict]:
    path = getattr(store, "local_config", None)
    if path is None:
        return {}
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:  # TOMLDecodeError is a ValueError
        raise Invalid(f"Could not read {path}: {e}") from e
    return _settings_sections(data, str(path))


def board_settings(store: TicketStore, section: str) -> dict:
    """One section of the board's settings, defaults filled in.

    Read afresh on every call and never cached, so a server that lives for
    weeks follows an edit at once (TASK-021 was that mistake). A section is
    taken whole: where the note has it, the local file's copy is not read.
    """
    found = (_note_settings(store) or {}).get(section)
    if found is None:
        found = _local_settings(store).get(section) or {}
    return {key: _in_force(section, key, found) for key in {**BOARD_SETTINGS[section], **found}}


def describe_settings(store: TicketStore) -> dict:
    """Every setting in force and where it came from -- ``llpm config``.

    ``source`` is ``note``, ``local`` or ``default``. ``known`` is False for a
    key llpm has no such setting for (a typo, usually): shown, and ignored."""
    note, local = _note_settings(store), _local_settings(store)
    settings, shadowed = [], []
    for section, defaults in BOARD_SETTINGS.items():
        source = "note" if section in (note or {}) else "local"
        found = (note or {}).get(section, local.get(section, {}))
        if source == "note" and section in local:
            shadowed.append(section)
        for key in [*defaults, *(k for k in found if k not in defaults)]:
            settings.append({
                "section": section,
                "key": key,
                "value": _in_force(section, key, found),
                "source": source if key in found else "default",
                "known": key in defaults or section == "fields",
            })
    path = getattr(store, "local_config", None)
    return {
        "note": getattr(store, "settings_ref", None),
        "note_exists": note is not None,
        "local_file": str(path) if path else None,
        "shadowed": shadowed,
        "settings": settings,
    }


_SETTINGS_NOTE_BODY = """
# Board settings

llpm reads this note's frontmatter: the CLI, the HTTP API and both MCP
transports all follow it, and an edit here takes effect on the next call.
`llpm config` prints what is in force.
"""


def push_settings(store: TicketStore) -> dict:
    """Copy the local file's board sections into the board's settings note,
    once -- ``llpm config push``. A note that exists is never overwritten."""
    ref = getattr(store, "settings_ref", None)
    if ref is None:
        raise Invalid(
            "This board is a local directory: its settings are the project's "
            ".llpm/config.toml, and there is no note to push them to."
        )
    sections = _local_settings(store)
    if not sections:
        known = ", ".join(f"[{name}]" for name in BOARD_SETTINGS)
        raise Invalid(f"The local config file has no board settings to push ({known}).")
    try:
        store.create_settings(parser.serialize_document(sections, _SETTINGS_NOTE_BODY))
    except FileExistsError as e:
        raise Conflict(
            f"The board already has a settings note, {ref}. Edit it there; nothing was changed."
        ) from e
    return {"note": ref, "sections": list(sections)}


# -- Ticket serialization ----------------------------------------------------

# Plan-structure fields (contract: vault stem
# repos.coaching_platfrom_saas.llpm.milestones) are free-form frontmatter, so
# the JSON shape normalizes them the way the marginalia board does: `resource`
# is stored comma-separated (set only splits tags) and `hours` may predate
# numeric coercion in `set`.
def _split_keys(value) -> list[str]:
    if value is None:
        return []
    parts = value if isinstance(value, list) else str(value).split(",")
    return [s for s in (str(p).strip() for p in parts) if s]


def _as_hours(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def children_index(tickets) -> dict[str, list[str]]:
    """parent id -> child ids, built once from an already-loaded ticket list.

    TASK-012: ``get_children`` reloads the whole board per call, which made every
    JSON listing O(n^2) in vault requests (153 tickets ~ 24k requests, ~16 min).
    Archived tickets are excluded, matching ``get_children(include_archive=False)``.
    """
    index: dict[str, list[str]] = {}
    for path, fm in tickets:
        parent = fm.get("parent")
        if parent and "archive" not in path.parts:
            index.setdefault(str(parent).upper(), []).append(fm.get("id"))
    return index


def board_index(tickets) -> dict[str, dict]:
    """ID -> frontmatter, from an already-loaded ticket list.

    The blocker half of what ``children_index`` does for parents: every blocker
    is an intra-board ID, so a board that is already in memory can resolve them
    without going back to the store. On the vault that is the difference
    between one request per blocker and none.
    """
    return {
        str(fm["id"]).upper(): fm for _, fm in tickets if fm.get("id")
    }


def _derive(
    store: TicketStore, fm: dict, by_id: dict[str, dict] | None = None
) -> tuple[str, list[dict], list[dict]]:
    """``(effective_status, blocker_details, waits_details)`` in one pass.

    ``parser.effective_status`` resolves every blocker to answer one yes/no
    question, and the caller then resolves them again for their details -- two
    ``store.read`` round trips per blocker, which on the vault store is two HTTP
    requests. Resolving once and deriving the status from the details it already
    has gives identical answers for half the traffic: a dangling or unparseable
    blocker comes back ``resolved: False``, which is exactly what made
    ``is_blocked`` say True.
    """
    blocker_details = (
        parser.get_blocker_details(store, fm, by_id) if fm.get("blockers") else []
    )
    waits_details = parser.get_waits_on_details(store, fm)

    stored = fm.get("status", "draft")
    if stored in parser.TERMINAL_STATUSES:
        return stored, blocker_details, waits_details

    blocked = (
        any(not d["resolved"] for d in blocker_details)
        or any(d["blocking"] for d in waits_details)
    )
    return ("blocked" if blocked else stored), blocker_details, waits_details


def ticket_dict(
    store: TicketStore,
    path: Path,
    fm: dict,
    body: str | None = None,
    children_by_parent: dict[str, list[str]] | None = None,
    board_by_id: dict[str, dict] | None = None,
    declared: dict[str, str | list[str]] | None = None,
) -> dict:
    """Serialize a ticket to the JSON output schema.

    If body is None, it is omitted (list mode). If provided, it is included (show mode).
    ``children_by_parent`` (from ``children_index``) lets listings resolve children
    without reloading the board per ticket; ``show`` passes nothing and pays one load.
    ``board_by_id`` (from ``board_index``) does the same for blockers, and
    ``declared`` (from ``declared_fields``) for the board's own fields.
    """
    eff_status, blocker_details, waits_details = _derive(store, fm, board_by_id)
    is_blocked = eff_status == "blocked"

    if children_by_parent is not None:
        child_ids = list(children_by_parent.get(str(fm["id"]).upper(), []))
    else:
        child_ids = [c["id"] for c in parser.get_children(store, fm["id"])]

    archived = "archive" in path.parts

    result = {
        "id": fm["id"],
        "type": fm["type"],
        "title": fm["title"],
        "gist": fm.get("gist"),
        "status": fm["status"],
        "effective_status": eff_status,
        "is_blocked": is_blocked,
        "awaiting": fm.get("awaiting"),
        "priority": fm["priority"],
        "effort": fm.get("effort"),
        "model_tier": fm.get("model_tier"),
        "model": fm.get("model"),
        "parent": fm.get("parent"),
        "children": child_ids,
        "blockers": [
            {"id": d["id"], "resolved": d["resolved"]}
            for d in blocker_details
        ],
        "serves": fm.get("serves") or [],
        "waits_on": waits_details,
        "after": fm.get("after") or [],
        "tags": fm.get("tags") or [],
        "requires_human": fm.get("requires_human", False),
        "milestone": fm.get("milestone"),
        "batch": fm.get("batch"),
        "resource": _split_keys(fm.get("resource")),
        "hours": _as_hours(fm.get("hours")),
        "origin": fm.get("origin"),
        "created_by": fm.get("created_by"),
        "commits": fm.get("commits") or [],
        "managed_by": fm.get("managed_by"),
        # None on a plain ticket; on one mirrored from an outside tracker
        # (FEAT-017), where it lives there and what it answers to.
        "tracker": {
            "kind": fm["tracker"],
            "id": fm.get("tracker_id"),
            "status": fm.get("tracker_status"),
            "url": fm.get("tracker_url"),
            "aliases": fm.get("aliases") or [],
        } if fm.get("tracker") else None,
        # Other names the ticket answers to ("T130"). On every ticket, because
        # a local or detached one keeps its handle and has no `tracker` (FEAT-018).
        "aliases": fm.get("aliases") or [],
        "created": fm.get("created"),
        "updated": fm.get("updated"),
        "completed": fm.get("completed"),
        "archived": archived,
        "path": str(path),
    }
    result.update(own_field_values(
        fm, declared_fields(store) if declared is None else declared
    ))

    if body is not None:
        result["body"] = body
        result["body_html"] = None

    return result


# Every key ``ticket_dict`` puts in a listing entry -- what ``fields=`` may ask
# for. ``body``/``body_html`` are deliberately absent: listings carry no bodies.
# Pinned against ``ticket_dict`` by a test, so the two can't drift apart.
TICKET_FIELDS = frozenset({
    "id", "type", "title", "gist", "status", "effective_status", "is_blocked",
    "awaiting", "priority", "effort", "model_tier", "model", "parent", "children",
    "blockers", "serves", "waits_on", "after", "tags", "requires_human",
    "milestone", "batch", "resource", "hours", "origin", "created_by",
    "commits", "managed_by", "tracker", "aliases", "created", "updated", "completed",
    "archived", "path",
})


# -- A board's own fields (TASK-026) -----------------------------------------
#
# The ``[fields]`` section of the board's settings declares facts the board
# wants kept on its tickets and llpm does not understand: a name, and ``text``,
# ``list`` or the list of words it may be. llpm stores, checks, shows and
# returns them, as top-level keys like any other field, and gives them no
# meaning.

FIELD_KINDS = ("text", "list")

_FIELD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _declaration_problem(name, kind) -> str | None:
    """Why one ``[fields]`` entry can't be used, or None."""
    if not isinstance(name, str) or not _FIELD_NAME_RE.match(name):
        return "a field name is letters, digits, '_' and '-', not starting with a digit or '-'"
    if name in RESERVED_FIELDS:
        return "llpm uses that name itself"
    if isinstance(kind, str) and kind in FIELD_KINDS:
        return None
    if isinstance(kind, list) and kind and all(
        isinstance(word, str) and word and word.strip() == word for word in kind
    ):
        return None
    return (f"a field is 'text', 'list' or a list of the words it may be, got {kind!r} "
            f"(in a note, quote words YAML reads as something else: 'yes', 'no', '1')")


def declared_fields(store: TicketStore) -> dict[str, str | list[str]]:
    """The board's own fields, checked: name -> ``"text"``, ``"list"`` or the
    words it may be. Read afresh per call, like every board setting."""
    declared = board_settings(store, "fields")
    for name, kind in declared.items():
        problem = _declaration_problem(name, kind)
        if problem:
            raise Invalid(f"[fields] {name}: {problem}.")
    return declared


def own_field_values(fm: dict, declared: dict[str, str | list[str]]) -> dict:
    """Each declared field's value on one ticket, always present: unset is None,
    or ``[]`` for a list. A value written before the field was declared is
    returned as it is, except that a list is always a list."""
    return {name: _as_list(fm.get(name)) if kind == "list" else fm.get(name)
            for name, kind in declared.items()}


def _undeclared(fm: dict, declared: dict[str, str | list[str]]) -> list[str]:
    """The keys on a ticket that are neither llpm's nor the board's own."""
    return [str(key) for key in fm if key not in LLPM_FIELDS and key not in declared]


def _coerce_own_field(field: str, value, kind: str | list[str]):
    """Check one value against the field's declared kind."""
    words = kind if isinstance(kind, list) else []
    if isinstance(value, str) and value in words:
        return value  # before the null spellings, so "none" can be a declared word
    if _is_null(value):
        return [] if kind == "list" else None
    if words:
        raise Invalid(f"Invalid {field} '{value}'. Must be one of: {', '.join(words)}")
    if kind == "list":
        items = value if isinstance(value, list) else [value]
        if not all(isinstance(item, str) for item in items):
            raise Invalid(f"Invalid {field} {value!r}. It must be a list of strings.")
        return _as_list(value)
    if not isinstance(value, str):
        raise Invalid(f"Invalid {field} {value!r}. It must be text.")
    return value


_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}


def _priority_key(fm: dict) -> tuple[int, str]:
    """Sort key for list/board output: priority high->low, then ID.

    Works on a raw frontmatter dict or on a ``ticket_dict`` result -- both
    carry ``priority`` and ``id``.
    """
    return (_PRIORITY_RANK.get(fm.get("priority"), 1), fm.get("id") or "")


# -- Read operations ---------------------------------------------------------

def _begin_read_scope(store: TicketStore) -> None:
    """Open a read scope on the store -- one service call is one scope.

    A store is allowed to cache reads inside a scope (``MdTreeStore`` keeps
    resolved ``waits_on`` stems, so a board listing resolves each distinct one
    once), and must not carry that cache across scopes: ``llpm serve`` and
    marginalia's ``/api/llpm`` mount keep one store per board alive for the life
    of the process, where a per-process cache froze a cross-board target's
    status until restart (TASK-021).

    Every path that derives blockers or waits starts at ``load_board`` (whole
    board) or ``read_ticket`` (one ticket), so opening the scope in those two
    covers the surface without a decorator on every function -- and without
    reopening it mid-board, which would cost one foreign read per ticket
    instead of one per distinct stem.

    Stores without the method no-op, like ``read_foreign``/``list_boards``.
    """
    fn = getattr(store, "begin_read_scope", None)
    if fn is not None:
        fn()


def load_board(
    store: TicketStore,
    *,
    include_archive: bool = False,
    declared: dict[str, str | list[str]] | None = None,
) -> list[dict]:
    """Every ticket on the board, serialized, sorted priority high->low then ID.

    The children index is built once for the whole board (TASK-012), so this is
    one pass over the store however many tickets there are. Callers that want a
    subset filter the result -- ``filter_tickets`` is pure, and a filtered
    listing still resolves children against the *whole* board. ``declared`` is
    ``declared_fields(store)``, from a caller that already read it.
    """
    if declared is None:
        declared = declared_fields(store)
    _begin_read_scope(store)
    tickets = parser.load_all_tickets(store, include_archive=include_archive)
    index = children_index(tickets)
    by_id = board_index(tickets)
    dicts = [
        ticket_dict(store, ref, fm, children_by_parent=index, board_by_id=by_id,
                    declared=declared)
        for ref, fm in tickets
    ]
    dicts.sort(key=_priority_key)
    return dicts


def check_fields(fields: list[str] | None, known: frozenset[str] = TICKET_FIELDS) -> None:
    """Reject a ``fields=`` selection naming something a listing doesn't carry.

    Separate from the filtering so callers can fail a typo *before* loading a
    board -- against the vault that load is hundreds of HTTP requests, and a
    misspelled field name is worth naming rather than silently dropping.
    """
    if fields is None:
        return
    unknown = [f for f in fields if f not in known]
    if unknown:
        raise Invalid(
            f"Unknown field(s): {', '.join(unknown)}. "
            f"Known fields: {', '.join(sorted(known))}"
        )


def _check_tier(tier: str | None) -> None:
    if tier is not None and tier not in parser.VALID_MODEL_TIERS:
        raise Invalid(
            f"Invalid model_tier: '{tier}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_MODEL_TIERS))}"
        )


# -- Review-queue filters (TASK-022) -----------------------------------------

def check_queue_filters(awaiting: str | None, older_than: int | None) -> list[str]:
    """Check a listing's ``awaiting`` (one value or several, comma-separated)
    and ``older_than`` (days) before a board is loaded; the awaiting values."""
    values = _as_list(awaiting)
    if awaiting is not None and (
        not values or any(v not in parser.VALID_AWAITING for v in values)
    ):
        unknown = ", ".join(v for v in values if v not in parser.VALID_AWAITING)
        raise Invalid(
            f"Invalid awaiting '{unknown or awaiting}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_AWAITING))}"
        )
    if older_than is not None and older_than < 0:
        raise Invalid(f"Invalid older_than '{older_than}'. Must be 0 or more days.")
    return values


def _waits_for(ticket: dict) -> str | None:
    """What a ticket waits on. A ticket in review that names nothing waits for
    a reviewer (FEAT-012)."""
    if ticket["awaiting"]:
        return ticket["awaiting"]
    return "reviewer" if ticket["status"] == "review" else None


def _updated_before(ticket: dict, cutoff: int) -> bool:
    """True when ``updated`` is before the day with ordinal ``cutoff``. A
    ticket with no readable date is not known to be old."""
    try:
        return date.fromisoformat(str(ticket["updated"])[:10]).toordinal() < cutoff
    except ValueError:
        return False


def filter_tickets(
    tickets: list[dict],
    *,
    status: str | None = None,
    type: str | None = None,
    parent: str | None = None,
    tier: str | None = None,
    fields: list[str] | None = None,
    stored_status: str | None = None,
    awaiting: str | None = None,
    older_than: int | None = None,
    today: str | None = None,
) -> list[dict]:
    """Filter and trim an already-loaded board. Pure -- no store access.

    ``status`` matches the *effective* status, so ``status=blocked`` finds
    tickets whose stored status is something else, and ``status=open`` never
    includes a blocked ticket: callers rely on open meaning workable.
    ``stored_status`` is its own filter on what the ticket is stored as
    (TASK-022), so ``status=blocked, stored_status=review`` is the review
    tickets something blocks. ``awaiting`` and
    ``older_than`` are ``check_queue_filters``'s. ``type`` is one ticket type
    or several comma-separated. ``tier`` keeps tickets tagged for that model
    tier and untagged ones, which any tier may take. ``fields`` trims each entry
    to the named keys (token cost is the point: a listing is often read by an
    agent that only wants ids and titles).
    """
    check_fields(fields)
    _check_tier(tier)
    if stored_status is not None and stored_status not in parser.VALID_STATUSES:
        raise Invalid(
            f"Invalid stored status: '{stored_status}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_STATUSES))} ('blocked' is derived, never stored)"
        )
    types = _as_list(type)
    waiting = check_queue_filters(awaiting, older_than)
    cutoff = None
    if older_than is not None:
        cutoff = date.fromisoformat(today or _today()).toordinal() - older_than

    results = []
    for t in tickets:
        if status and t["effective_status"] != status:
            continue
        if stored_status and t["status"] != stored_status:
            continue
        if waiting and _waits_for(t) not in waiting:
            continue
        if cutoff is not None and not _updated_before(t, cutoff):
            continue
        if types and t["type"] not in types:
            continue
        if tier is not None and t["model_tier"] not in (None, tier):
            continue
        if parent and str(t["parent"] or "").upper() != parent.upper():
            continue
        results.append(t)

    if fields is not None:
        results = [{f: t[f] for f in fields if f in t} for t in results]
    return results


def list_tickets(
    store: TicketStore,
    *,
    status: str | None = None,
    type: str | None = None,
    parent: str | None = None,
    tier: str | None = None,
    ready: bool = False,
    include_archive: bool = False,
    fields: list[str] | None = None,
    awaiting: str | None = None,
    older_than: int | None = None,
    today: str | None = None,
    stored_status: str | None = None,
) -> list[dict]:
    """The listing behind ``llpm list --json`` and ``GET /{repo}/tickets``.

    ``ready`` narrows it to what could be worked on now and adds ``problems``
    and ``after_satisfied`` to each entry (``ready_tickets``). Those need one
    body read per ready ticket; without it a listing reads no bodies.
    """
    # Before the board load, so a typo costs nothing.
    known = TICKET_FIELDS | READY_FIELDS if ready else TICKET_FIELDS
    if fields is not None and not known.issuperset(fields):
        known = known | frozenset(declared_fields(store))
    check_fields(fields, known)
    _check_tier(tier)
    check_queue_filters(awaiting, older_than)
    if ready:
        if status and status != "open":
            raise Invalid(f"A ready ticket is an open one: ready and status '{status}' "
                          f"cannot be combined.")
        found = ready_tickets(store, type=type, parent=parent, tier=tier,
                              awaiting=awaiting, older_than=older_than, today=today)
    else:
        board = load_board(store, include_archive=include_archive)
        found = filter_tickets(board, status=status, type=type, parent=parent, tier=tier,
                               stored_status=stored_status, awaiting=awaiting,
                               older_than=older_than, today=today)
    if fields is not None:
        found = [{f: t[f] for f in fields if f in t} for t in found]
    return found


def read_ticket(store: TicketStore, ticket_id: str) -> tuple[Path, dict, str]:
    """Locate and parse one ticket, or raise ``NotFound``.

    The raw ``(ref, frontmatter, body)`` triple: what every mutation starts
    from, and what the CLI's text renderers need (they print blocker titles and
    statuses, which the compact ticket dict deliberately drops).
    """
    _begin_read_scope(store)
    found = store.read(ticket_id)
    if found is None:
        alias = resolve_id(store, ticket_id)
        if alias != ticket_id:
            found = store.read(alias)
    if found is None:
        raise NotFound(f"Ticket '{ticket_id}' not found.")
    return found


def get_ticket(store: TicketStore, ticket_id: str, *, body: bool = True) -> dict:
    """One serialized ticket -- ``llpm show --json`` / ``GET /{repo}/tickets/{id}``."""
    ref, fm, text = read_ticket(store, ticket_id)
    return ticket_dict(store, ref, fm, body=text if body else None)


def list_boards(store: TicketStore) -> list[str]:
    """Repo names that have an llpm board, for a store that can see the whole
    vault. Stores that only know their own board (LocalDirStore, and anything
    predating ``list_boards``) answer ``[]`` rather than raising -- the same
    degrade rule ``read_foreign`` and ``subnotes`` follow.
    """
    fn = getattr(store, "list_boards", None)
    if fn is None:
        return []
    return fn()


# -- Dispatch readiness (TASK-014) -------------------------------------------

def dispatch_settings(store: TicketStore) -> tuple[dict[str, str], list[str]]:
    """The board's ``[dispatch]`` settings (TASK-027), checked: the heading
    each ticket type states its criteria under, and the ``lint`` codes that
    keep a ticket out of ``llpm next``."""
    settings = board_settings(store, "dispatch")
    headings = settings["criteria_heading"]
    if not isinstance(headings, dict) or not all(
        isinstance(h, str) and h.strip() for h in headings.values()
    ):
        raise Invalid(
            f"[dispatch] criteria_heading must map a ticket type to a heading, "
            f"e.g. task = \"Done when\"; got {headings!r}."
        )
    hold_back = _as_list(settings["hold_back"])
    known = [code for code in parser.DISPATCH_PROBLEMS if code != "card"]
    unknown = [code for code in hold_back if code not in known]
    if unknown:
        raise Invalid(
            f"Unknown reason(s) in [dispatch] hold_back: {', '.join(unknown)}. "
            f"Known reasons: {', '.join(known)}"
        )
    return headings, hold_back


# What ``lint_tickets(status=...)`` will filter on: every stored status plus
# the derived one, because the filter runs against the *effective* status like
# every other listing filter in llpm.
LINT_STATUSES = parser.VALID_STATUSES | {"blocked"}


def lint_tickets(
    store: TicketStore, *, ids: list[str] | None = None, status: str | None = "open"
) -> list[dict]:
    """Dispatch-readiness report: the tickets a worker should NOT be handed yet.

    Only tickets WITH problems come back -- an empty list is the clean answer,
    which is what makes it a gate a bridge can run before spawning a worker
    (``if lint: don't dispatch``) as well as a report a planner can read.

    ``ids`` lints exactly those tickets, in the order given, whatever their
    status (an unknown one raises ``NotFound``, because a caller naming a
    ticket means it). Otherwise the candidates are the tickets whose
    *effective* status matches ``status`` -- ``"open"``, the ready set, by
    default; ``None`` for the whole board -- in the board's own priority order.

    Cost: a board listing carries NO bodies (a board is read once, frontmatter
    only), and judging acceptance criteria needs one. So this reads the body of
    each *candidate* individually and of nothing else -- one extra request per
    candidate on a vault store, never one per ticket on the board.

    An entry with ``undeclared-field`` among its problems also carries
    ``"undeclared"``, the keys in question (TASK-026).
    """
    if status is not None and status not in LINT_STATUSES:
        raise Invalid(
            f"Invalid status: '{status}'. Must be one of: "
            f"{', '.join(sorted(LINT_STATUSES))}"
        )

    declared = declared_fields(store)
    whole = load_board(store, declared=declared)
    by_id = {str(t["id"]).upper(): t for t in whole if t.get("id")}
    if ids:
        candidates = []
        for ticket_id in ids:
            _ref, fm, body = read_ticket(store, ticket_id)
            effective, _blockers, _waits = _derive(store, fm)
            candidates.append((fm, body, effective))
    else:
        board = filter_tickets(whole, status=status)
        candidates = []
        for entry in board:
            if is_card(store, entry):
                continue  # a person's card is never a dispatch candidate (FEAT-018)
            _ref, fm, body = read_ticket(store, entry["id"])
            candidates.append((fm, body, entry["effective_status"]))

    headings, _hold_back = dispatch_settings(store) if candidates else ({}, [])
    report = []
    for fm, body, effective in candidates:
        # A card named on purpose gets the one reason that matters: missing
        # criteria or a missing tier are not defects on something nobody dispatches.
        undeclared = []
        if is_card(store, fm):
            problems = ["card"]
        else:
            entry = by_id.get(str(fm.get("id")).upper()) or {}
            undeclared = _undeclared(fm, declared)
            problems = (_board_problems(entry, by_id)
                        + parser.dispatch_problems(fm, body, headings)
                        + (["undeclared-field"] if undeclared else []))
        if problems:
            report.append({
                "id": fm.get("id"),
                "type": fm.get("type"),
                "title": fm.get("title"),
                "status": effective,
                "problems": problems,
                **({"undeclared": undeclared} if undeclared else {}),
            })
    return report


# -- Ready-ticket selection (FEAT-009) ---------------------------------------

def _after_satisfied(
    store: TicketStore, fm_or_ticket: dict, board_by_id: dict[str, dict]
) -> bool:
    """True when every ``after`` target of this ticket is complete/closed.

    The ``after`` tie-break, and nothing more: this edge is soft precedence and
    never removes a ticket from the ready set (``after_add`` even permits
    cycles) -- it only decides which of two otherwise-equal tickets a worker is
    handed first.

    Targets resolve from the board already in memory, with a MISS falling
    through to ``store.read`` -- the same rule ``parser.get_blocker_details``
    follows, and for the same reason: an active-only board map doesn't carry
    archived tickets, and an archived target is a *finished* one, not a
    dangling one. A target that genuinely can't be read (deleted, unparseable)
    is not satisfied, which ranks the ticket after its peers rather than
    hiding it.
    """
    for target in fm_or_ticket.get("after") or []:
        hit = board_by_id.get(str(target).upper())
        if hit is None:
            try:
                found = store.read(str(target))
            except (ValueError, yaml.YAMLError):
                return False
            if found is None:
                return False
            hit = found[1]
        if hit.get("status") not in parser.RESOLVED_STATUSES:
            return False
    return True


_FINISHED = ("complete", "closed")


def _board_problems(entry: dict, by_id: dict[str, dict]) -> list[str]:
    """The problems only the board can see, for one listing entry:
    ``open-children`` when a ticket below it is not finished, so the work is
    those tickets (an epic, or a feature split into tasks). A child that has
    left the board (archived) counts as finished."""
    for child in entry.get("children") or []:
        below = by_id.get(str(child).upper())
        if below is not None and below["status"] not in _FINISHED:
            return ["open-children"]
    return []


def _top_parent(entry: dict, by_id: dict[str, dict]) -> dict | None:
    """The top of this ticket's parent chain, or None with no parent on the
    board (TASK-034). Whatever its type -- an epic, a feature with nothing above
    it, a person's card: it is where a planner sets importance once for all the
    work below. The chain ends at the last ancestor still on the board (an
    archived parent ends it), and a loop ends where it closes."""
    top, seen = None, {str(entry.get("id")).upper()}
    parent = entry.get("parent")
    while parent and str(parent).upper() not in seen:
        above = by_id.get(str(parent).upper())
        if above is None:
            break
        seen.add(str(parent).upper())
        top, parent = above, above.get("parent")
    return top


# What a ready listing adds to each entry, beside ``TICKET_FIELDS``.
READY_FIELDS = frozenset({"problems", "after_satisfied", "top_parent", "top_parent_priority"})


def _ready_and_cards(
    store: TicketStore,
    headings: dict[str, str],
    *,
    type: str | None = None,
    parent: str | None = None,
    tier: str | None = None,
    **queue,
) -> tuple[list[dict], int]:
    """The ready tickets, and how many open cards were passed over. ``queue``
    is ``filter_tickets``'s ``awaiting`` / ``older_than`` / ``today``."""
    declared = declared_fields(store)
    board = load_board(store, declared=declared)
    by_id = {str(t["id"]).upper(): t for t in board if t.get("id")}
    ready, cards_open = [], 0
    for entry in filter_tickets(board, status="open", type=type, parent=parent, tier=tier,
                                **queue):
        if is_card(store, entry):
            cards_open += 1  # the work is the tickets below a card (FEAT-018)
            continue
        _ref, fm, body = read_ticket(store, entry["id"])
        top = _top_parent(entry, by_id)
        ready.append({
            **entry,
            "problems": _board_problems(entry, by_id)
                        + parser.dispatch_problems(fm, body, headings)
                        + (["undeclared-field"] if _undeclared(fm, declared) else []),
            "after_satisfied": _after_satisfied(store, entry, by_id),
            "top_parent": top["id"] if top else None,
            "top_parent_priority": top["priority"] if top else None,
        })
    return ready, cards_open


def ready_tickets(
    store: TicketStore,
    *,
    type: str | None = None,
    parent: str | None = None,
    tier: str | None = None,
    awaiting: str | None = None,
    older_than: int | None = None,
    today: str | None = None,
) -> list[dict]:
    """Every ticket that could be worked on now -- ``llpm list --ready``.

    Facts, with no opinion of llpm's: stored ``open``, nothing blocking it
    (``blockers``, ``waits_on``), not a person's card. Missing criteria, effort
    or tier, or ``requires_human``, take nothing off this list; they are in
    each entry's ``problems`` (``llpm lint``'s codes). With ``after_satisfied``
    and ``top_parent`` / ``top_parent_priority`` (the top of its parent chain,
    None without one) beside the usual fields, that is what a caller needs to
    choose for itself.

    Cost: one board load, then one body read per ready ticket that passes the
    filters -- ``problems`` needs a body and a board listing carries none.
    """
    headings, _hold_back = dispatch_settings(store)
    return _ready_and_cards(store, headings, type=type, parent=parent, tier=tier,
                            awaiting=awaiting, older_than=older_than, today=today)[0]


def next_report(
    store: TicketStore, *, type: str | None = None, tier: str | None = None, limit: int = 1
) -> dict:
    """``next_tickets`` with its reasons: ``{"tickets": [...], "open": n,
    "held_back": {code: n}}``. ``open`` counts the open tickets the filters let
    through; one held back for two reasons counts under both."""
    _check_tier(tier)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise Invalid(f"Invalid limit: '{limit}'. Must be a positive integer.")

    headings, hold_back = dispatch_settings(store)
    ready, cards_open = _ready_and_cards(store, headings, type=type, tier=tier)

    counts = {"card": cards_open}
    offered = []
    for t in ready:
        reasons = [code for code in t["problems"] if code in hold_back]
        for code in reasons:
            counts[code] = counts.get(code, 0) + 1
        if not reasons:
            offered.append(t)

    # A ticket with no parent stands in for its own top, so it neither gains
    # nor loses against the tickets that have one (TASK-034).
    offered.sort(key=lambda t: (
        _PRIORITY_RANK.get(t["priority"], 1),
        _PRIORITY_RANK.get(t["top_parent_priority"] or t["priority"], 1),
        0 if t["after_satisfied"] else 1,
        t["id"],
    ))
    return {
        # The plain listing shape: a caller weighing `problems` wants the ready list.
        "tickets": [{k: v for k, v in t.items() if k not in READY_FIELDS}
                    for t in offered[:limit]],
        "open": len(ready) + cards_open,
        "held_back": {code: counts[code] for code in parser.DISPATCH_PROBLEMS
                      if counts.get(code)},
    }


def next_tickets(
    store: TicketStore, *, type: str | None = None, tier: str | None = None, limit: int = 1
) -> list[dict]:
    """One ordering over ``ready_tickets``, best first -- ``llpm next``.

    A convenience, not the only way to choose (TASK-027): the ready tickets,
    less those with a problem the board's ``[dispatch] hold_back`` names,
    sorted priority high->low, then the priority of the top of its parent
    chain (its epic; its own priority when it has no parent -- TASK-034), then
    ``after`` (all targets complete or closed first), then ID. Every input to
    that order is something a planner set on the tickets, and it is a total
    order, so the same board always yields the same list. A caller that wants
    to decide for itself reads the ready list, which carries each of them.

    It SELECTS -- it writes nothing, claims nothing and flips no status, so two
    workers calling it concurrently both get the same answer; claiming is still
    ``llpm status <ID> in-progress`` and still not compare-and-swap.

    ``type`` is one ticket type or several comma-separated. ``tier`` admits
    untagged tickets too, which only matters on a board that does not hold back
    ``no-tier``.
    """
    return next_report(store, type=type, tier=tier, limit=limit)["tickets"]


# -- Write operations --------------------------------------------------------

def _today() -> str:
    """Today as YYYY-MM-DD -- the fallback when a caller supplies no date.

    The CLI has its own mockable ``commands._today`` that the whole CLI test
    suite patches, and it passes the result in as ``today=``. A write that
    arrives over HTTP has no such clock and stamps the server's day.
    """
    return date.today().isoformat()


def write_ticket(store: TicketStore, ref: Path, fm: dict, body: str) -> None:
    """Chokepoint for every ticket mutation: stamps the ownership key
    (``managed_by: llpm``, decision 6 -- the k8s kind/managed-by split) so
    tickets self-describe their write path, then writes through the store."""
    fm.setdefault("managed_by", "llpm")
    store.write(ref, fm, body)


def _merge_commits(existing: list[str], new_shas: list[str]) -> list[str]:
    """Append new SHAs, prefix-aware so short and full forms of the same
    commit don't both land in the list. Never removes entries."""
    merged = list(existing)
    for sha in new_shas:
        sha = sha.strip()
        if not sha:
            continue
        if not any(m.startswith(sha) or sha.startswith(m) for m in merged):
            merged.append(sha)
    return merged


def _check_status(status: str, awaiting: str | None) -> None:
    """The values ``set_status`` accepts, checkable before any ticket is read."""
    if status not in parser.VALID_STATUSES:
        raise Invalid(
            f"Invalid status: '{status}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_STATUSES))}"
        )

    # awaiting: -- review-queue discriminator (FEAT-012). Only meaningful
    # alongside a transition INTO review -- error loudly otherwise rather
    # than silently accepting a value that would have no effect.
    if awaiting is not None:
        if status != "review":
            raise Invalid(
                f"--awaiting is only valid when the target status is "
                f"'review' (got '{status}')."
            )
        if awaiting not in parser.VALID_AWAITING:
            raise Invalid(
                f"Invalid awaiting '{awaiting}'. Must be one of: "
                f"{', '.join(sorted(parser.VALID_AWAITING))}"
            )


def set_status(
    store: TicketStore,
    ticket_id: str,
    status: str,
    *,
    awaiting: str | None = None,
    commits: list[str] | None = None,
    today: str | None = None,
    include_ticket: bool = False,
    note: str | None = None,
) -> dict:
    """Change a ticket's status -- ``llpm status`` and ``POST …/status``.

    On a ticket mirrored from an outside tracker the tracker is told first
    (FEAT-017): its refusal raises ``TrackerRefused`` and the ticket is left as
    it was. ``note`` is a line to leave with the move -- a comment on the
    tracker's card -- and is only meaningful there.

    One read, one write. ``commits`` are SHAs to record, already gathered by
    the caller: the CLI harvests them from its CWD git repo (``commands.
    _harvest_commits``) and the API takes them in the request body, because the
    server has no checkout and must never run git.

    Returns the transition, not a ticket::

        {"id", "previous_status", "status", "commits_captured"}

    plus ``"ticket"`` (the serialized ticket dict) when ``include_ticket`` is
    set. It is opt-in because serializing re-derives blockers and waits and
    loads the whole board for ``children`` -- dozens of vault round trips that
    the CLI, which only prints ``ID: old -> new``, has no use for.

    Raises ``NotFound`` for an unknown id and ``Invalid`` for a status or
    ``awaiting`` value llpm's rules reject, with the message text the CLI has
    always printed.
    """
    _check_status(status, awaiting)

    ref, fm, body = read_ticket(store, ticket_id)
    previous_status = fm["status"]
    stamp = today or _today()

    tracker = _owning_tracker(store, fm, "its status")
    if tracker is None and note is not None:
        raise Invalid("--note is only valid on a ticket mirrored from an outside tracker.")
    if tracker is not None:
        raw = _tracker_call(tracker.to_tracker_status, status, awaiting)
        _tracker_call(tracker.set_status, fm["tracker_id"], raw, note)
        fm["tracker_status"] = raw

    fm["status"] = status
    fm["updated"] = stamp

    # Self-clear: every transition drops any prior 'awaiting', then re-adds
    # it only if one was passed on THIS call (already constrained to
    # status == "review" above).
    fm.pop("awaiting", None)
    if awaiting is not None:
        fm["awaiting"] = awaiting

    if status == "complete" and not fm.get("completed"):
        fm["completed"] = stamp

    # Commit capture (FEAT-007). Which SHAs reach here is the caller's call;
    # merging them onto commits[] is the rule.
    captured = 0
    if commits:
        existing = list(fm.get("commits") or [])
        merged = _merge_commits(existing, list(commits))
        captured = len(merged) - len(existing)
        if merged:
            fm["commits"] = merged

    write_ticket(store, ref, fm, body)

    result = {
        "id": fm["id"],
        "previous_status": previous_status,
        "status": status,
        "commits_captured": captured,
    }
    if include_ticket:
        result["ticket"] = ticket_dict(store, ref, fm, body=body)
    return result


# -- Create (TASK-018) -------------------------------------------------------

_MAX_CREATE_RETRIES = 3

# `gist` is one plain sentence a person would say about the ticket -- what it
# gets done, in words someone who never read the body understands. The title is
# often an agent's label for the work, and a planning chat that only says
# "TASK-021" leaves the reader to ask; the gist is the answer kept on the
# ticket. One line and short, because it is shown in place of the title.
GIST_MAX = 160

# The line `create` prints (and MCP returns) for a ticket filed without one.
# The tool surface is where every filing agent looks, so the nudge lives here
# rather than in each project's CLAUDE.md.
GIST_HINT = (
    "No gist. Add one plain sentence saying what this ticket gets done, the way "
    "you'd say it to a person: llpm set {id} gist=\"...\""
)


def _clean_gist(value) -> str | None:
    """Validate a gist: one line, at most ``GIST_MAX`` characters. Blank -> None."""
    if _is_null(value):
        return None
    gist = " ".join(str(value).split())
    if not gist:
        return None
    if "\n" in str(value).strip():
        raise Invalid("A gist is one line: a single plain sentence.")
    if len(gist) > GIST_MAX:
        raise Invalid(
            f"A gist is at most {GIST_MAX} characters ({len(gist)} given): one "
            f"plain sentence, not a description."
        )
    return gist


def _gist_result(result: dict, gist: str | None) -> None:
    result["gist"] = gist
    if not gist:
        result["hint"] = GIST_HINT.format(id=result["id"])


def _insert_gist(content: str, gist: str) -> str:
    """Put ``gist:`` on the line after ``title:``, where a reader looks for it."""
    line = yaml.safe_dump({"gist": gist}, default_flow_style=False,
                          allow_unicode=True, width=10**6).strip()
    out, n = re.subn(r"^(title:.*)$", lambda m: m.group(1) + "\n" + line,
                     content, count=1, flags=re.MULTILINE)
    return out if n else _inject_frontmatter(content, {"gist": gist})


def _slugify(title: str) -> str:
    """Convert title to UPPER_SNAKE_CASE for filenames."""
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", "", title)
    return "_".join(cleaned.upper().split())


def _as_list(value) -> list[str]:
    """``"a,b"`` or ``["a", "b"]`` -> ``["a", "b"]``.

    The two callers spell a list differently: argparse collects one
    comma-joined string, JSON carries an array. Both mean the same thing, so
    the service takes either rather than making one caller pre-convert.
    """
    if value is None:
        return []
    parts = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return [s for s in (str(p).strip() for p in parts) if s]


def resolve_template(store: TicketStore, ticket_type: str) -> str:
    """Template text for a ticket type: store first, then bundled.

    Store-first is what lets a board override a template (a vault
    ``templates.*`` note, or the copies ``llpm init`` puts in a local docs
    root) without every board needing to be seeded.
    """
    text = store.read_blob(f"templates/{ticket_type}.md")
    if text is not None:
        return text
    bundled = Path(str(importlib_resources.files("llpm") / "templates" / f"{ticket_type}.md"))
    if bundled.exists():
        return bundled.read_text(encoding="utf-8")
    raise Invalid(f"No template found for type '{ticket_type}'.")


def inject_provenance(content: str, origin: str, created_by: str | None) -> str:
    """Append provenance + ownership keys to rendered template frontmatter.

    Textual insertion (not re-serialization) so template enum-hint comments
    survive into the created ticket. Keys the template already carries are
    left alone.
    """
    try:
        fm, _ = parser.parse_text(content, source="<template>")
    except (ValueError, yaml.YAMLError):
        return content  # malformed template: let create fail/succeed as before

    lines = []
    if "managed_by" not in fm:
        lines.append("managed_by: llpm")
    if "origin" not in fm:
        lines.append(f"origin: {origin}")
    if created_by and "created_by" not in fm:
        # created_by is caller input -- serialize the one line properly
        lines.append(yaml.safe_dump({"created_by": created_by}, default_flow_style=False).strip())
    if "commits" not in fm:
        lines.append("commits: []")
    if not lines:
        return content

    parts = content.split("---", 2)
    fm_block = parts[1].rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    return "---" + fm_block + "---" + parts[2]


def _inject_frontmatter(content: str, extra: dict) -> str:
    """Append keys to a rendered ticket's frontmatter, textually (see
    ``inject_provenance`` for why not a parse/dump round trip)."""
    parts = content.split("---", 2)
    if len(parts) < 3 or not extra:
        return content
    lines = yaml.safe_dump(extra, sort_keys=False, default_flow_style=False,
                           allow_unicode=True).rstrip("\n")
    return "---" + parts[1].rstrip("\n") + "\n" + lines + "\n---" + parts[2]


def _render_template(
    template_text: str,
    *,
    ticket_id: str,
    title: str,
    gist: str | None = None,
    today: str,
    status: str,
    priority: str,
    effort: str | None,
    parent: str | None,
    serves: list[str],
    tags: list[str],
    requires_human: bool,
    body: str | None,
    origin: str,
    created_by: str | None,
) -> str:
    """Fill a template by string substitution, not by re-serializing YAML.

    The templates carry enum-hint comments (``status: draft  # draft|open|…``)
    that a parse/dump round trip would eat, so each optional field is a
    targeted replacement of the default the template ships with.
    """
    content = template_text
    content = content.replace("__ID__", ticket_id)
    content = content.replace("__TITLE__", title)
    content = content.replace("__DATE__", today)
    if gist:
        content = _insert_gist(content, gist)

    # Replace status/priority in the template line (preserve comment)
    content = re.sub(
        r"^(status:\s*)draft(\s*#.*)$",
        rf"\g<1>{status}\2",
        content,
        count=1,
        flags=re.MULTILINE,
    )
    content = re.sub(
        r"^(priority:\s*)medium(\s*#.*)$",
        rf"\g<1>{priority}\2",
        content,
        count=1,
        flags=re.MULTILINE,
    )
    if effort:
        content = re.sub(
            r"^(effort:\s*)null(\s*#.*)$",
            rf"\g<1>{effort}\2",
            content,
            count=1,
            flags=re.MULTILINE,
        )
    if parent:
        content = content.replace("parent: null", f"parent: {parent}", 1)
    if serves:
        content = content.replace("serves: []", "serves: [" + ", ".join(serves) + "]", 1)
    if tags:
        content = content.replace("tags: []", "tags: [" + ", ".join(tags) + "]", 1)
    if requires_human:
        content = content.replace("requires_human: false", "requires_human: true", 1)

    if body:
        # Split on the second --- to get frontmatter vs body
        parts = content.split("---", 2)
        if len(parts) >= 3:
            content = parts[0] + "---" + parts[1] + "---\n" + body

    return inject_provenance(content, origin, created_by)


def create_ticket(
    store: TicketStore,
    ticket_type: str,
    title: str,
    *,
    gist: str | None = None,
    body: str | None = None,
    parent: str | None = None,
    priority: str | None = None,
    effort: str | None = None,
    tags=None,
    requires_human: bool = False,
    origin: str = "agent",
    created_by: str | None = None,
    serves=None,
    triage: bool = False,
    auto_approve=None,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """File a new ticket -- ``llpm create`` and ``POST /{repo}/tickets``.

    ``origin`` defaults to ``agent`` because that is the safe assumption for a
    caller that didn't say: agent-origin tickets land ``draft`` unless their
    type is on ``auto_approve``. Resolving provenance from the *environment*
    (``LLPM_ORIGIN``, ``LLPM_CREATED_BY``, a git user) is deliberately CLI-only
    -- over HTTP the caller must say who it is, so ``commands`` resolves it and
    passes the answer in.

    ``auto_approve`` is the board's ``[intake] auto_approve`` list (FEAT-011,
    policy-as-data). "Kind" for that policy is the ticket ``type`` -- there is
    no separate kind taxonomy in the schema. Callers leave it None and the
    board's own settings answer (``board_settings``, TASK-023), so the CLI, the
    HTTP mount and both MCP transports cannot differ; a list overrides them.
    A board that sets nothing gets the conservative answer (agent -> draft).

    Goal attachment is never enforced here: creation always succeeds whatever
    ``serves``/``parent``/``triage`` say (ruling from Ben+fable 2026-08-01).
    ``llpm orphans`` is the pull-based report that surfaces the gap.

    ``gist`` is optional so creation never fails for want of one, but a ticket
    filed without it comes back with ``"hint"`` (``GIST_HINT``), which the CLI
    prints and MCP returns -- the nudge lives in the tool, not in every
    project's CLAUDE.md.

    Returns ``{"id", "type", "title", "status", "path"}`` (+ ``"gist"``, and
    ``"hint"`` when there is none) -- plus ``"ticket"`` (the full serialized
    dict) when ``include_ticket`` is set, which the router answers with and
    the CLI printer has no use for.
    """
    title = (title or "").strip()
    if not title:
        raise Invalid("Title is required.")
    gist = _clean_gist(gist)

    if origin not in parser.VALID_ORIGINS:
        raise Invalid(
            f"Invalid origin '{origin}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_ORIGINS))}"
        )
    if priority is not None and priority not in parser.VALID_PRIORITIES:
        raise Invalid(
            f"Invalid priority '{priority}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_PRIORITIES))}"
        )
    if effort is not None and effort not in parser.VALID_EFFORTS:
        raise Invalid(
            f"Invalid effort '{effort}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_EFFORTS))}"
        )

    serve_list = _as_list(serves)
    if serve_list and ticket_type not in parser.SERVES_TYPES:
        raise Invalid(
            f"'serves' is only valid on epics/features ('{ticket_type}' "
            f"cannot carry it). Tasks serve goals via their parent."
        )

    tag_list = _as_list(tags)
    if triage and "triage" not in tag_list:
        tag_list.append("triage")

    template_text = resolve_template(store, ticket_type)

    if parent:
        # A card may be named by its alias (`--parent T130`).
        parent = resolve_id(store, parent)
        if not store.exists(parent):
            raise Invalid(f"Parent ticket '{parent}' not found.")

    # A body means someone already wrote the spec, so the ticket is workable;
    # a bare template body is a placeholder, hence draft. The intake policy
    # then overrides that for unapproved agent-origin kinds (FEAT-011).
    status = "open" if body else "draft"
    if origin == "agent":
        if auto_approve is None:
            auto_approve = board_settings(store, "intake")["auto_approve"]
        if ticket_type not in _as_list(auto_approve):
            status = "draft"

    stamp = today or _today()

    # On a board with a tracker, `[tracker] create` says whose the new ticket
    # is (FEAT-018). "local", the default: llpm's own, made below like on any
    # board, and the tracker never hears of it -- a `parent` that is a card is
    # just this ticket's edge. "tracker": a card, made there first.
    tracker = tracker_of(store)
    if tracker is not None and tracker.creates_cards:
        # The tracker assigns the id (FEAT-017): the card is created there
        # first, and the mirror ticket takes the id it answers with.
        if parent:
            parent_tid = _tracker_id_of(store, parent, {"id": title, "tracker": tracker.kind})
        raw = _tracker_call(tracker.to_tracker_status, status)
        ticket_id = _tracker_call(tracker.create, {
            "title": title, "description": body or "", "status": raw,
            "priority": priority or "medium",
        })
        if parent:
            _tracker_call(tracker.relate, ticket_id, "parent", parent_tid)
        content = _render_template(
            template_text, ticket_id=ticket_id, title=title, gist=gist, today=stamp, status=status,
            priority=priority or "medium", effort=effort, parent=parent, serves=serve_list,
            tags=tag_list, requires_human=requires_human, body=body, origin=origin,
            created_by=created_by,
        )
        content = _inject_frontmatter(content, {
            "tracker": tracker.kind, "tracker_id": ticket_id, "tracker_status": raw,
            "aliases": tracker.aliases_for(title),
        })
        filename = f"{ticket_id}_{_slugify(title)}.md"
        try:
            ref = store.create_exclusive(filename, content)
        except FileExistsError as e:
            raise Conflict(
                f"The tracker created {ticket_id}, and the mirror already has a ticket "
                f"with that id. Run 'llpm pull'."
            ) from e
        result = {"id": ticket_id, "type": ticket_type, "title": title,
                  "status": status, "path": str(ref)}
        _gist_result(result, gist)
        if include_ticket:
            fm, text = parser.parse_text(content, source=filename)
            result["ticket"] = ticket_dict(store, ref, fm, body=text, children_by_parent={})
        return result

    aliases = _local_aliases(store, title)

    for _ in range(_MAX_CREATE_RETRIES):
        ticket_id = parser.next_id(store, ticket_type)
        filename = f"{ticket_id}_{_slugify(title)}.md"
        content = _render_template(
            template_text,
            ticket_id=ticket_id,
            title=title,
            gist=gist,
            today=stamp,
            status=status,
            priority=priority or "medium",
            effort=effort,
            parent=parent,
            serves=serve_list,
            tags=tag_list,
            requires_human=requires_human,
            body=body,
            origin=origin,
            created_by=created_by,
        )
        if aliases:
            content = _inject_frontmatter(content, {"aliases": aliases})
        try:
            ref = store.create_exclusive(filename, content)
        except FileExistsError:
            continue  # another agent took this id between next_id and create

        result = {
            "id": ticket_id,
            "type": ticket_type,
            "title": title,
            "status": status,
            "path": str(ref),
        }
        _gist_result(result, gist)
        if include_ticket:
            # Serialize what we just wrote rather than reading it back: a
            # brand-new ticket has no children, so the board load `ticket_dict`
            # would otherwise pay for is pure waste.
            fm, text = parser.parse_text(content, source=filename)
            result["ticket"] = ticket_dict(store, ref, fm, body=text,
                                           children_by_parent={})
        return result

    raise Conflict(
        f"Could not create ticket after {_MAX_CREATE_RETRIES} retries (ID collision)."
    )


# -- set_fields (TASK-018) ---------------------------------------------------

# Written by the system, never by a caller: identity, the dates llpm stamps,
# and the FEAT-007 provenance keys.
FORBIDDEN_FIELDS = frozenset({
    "id", "type", "created", "updated", "completed",
    "origin", "created_by", "commits", "managed_by",
    *tracker_mod.TRACKER_FIELDS,
})

# Settable, but only through the command that owns the rule. The hints name
# CLI commands because that is llpm's own wording for the mistake; an HTTP
# caller reads them as "this field has a dedicated endpoint".
FIELD_REDIRECTS = {
    "status": "Use 'llpm status'.",
    "blockers": "Use 'llpm blocker'.",
    "serves": "Use 'llpm serves'.",
    "waits_on": "Use 'llpm waits'.",
    "after": "Use 'llpm after'.",
    "awaiting": "Use 'llpm status <id> review --awaiting <value>'.",
}

# What `set` takes besides the board's own fields.
SETTABLE_FIELDS = frozenset({
    "title", "gist", "priority", "effort", "model_tier", "model", "parent", "tags",
    "requires_human", "milestone", "batch", "resource", "hours", "branch",
    "origin_request",
})

# Every key llpm itself may write to a ticket.
LLPM_FIELDS = SETTABLE_FIELDS | FORBIDDEN_FIELDS | frozenset(FIELD_REDIRECTS) | {"export_base"}

# Names a board may not declare: those, and the keys llpm adds to the JSON.
RESERVED_FIELDS = LLPM_FIELDS | TICKET_FIELDS | READY_FIELDS | {"body", "body_html"}

# `set` values arrive as strings from the CLI. Numeric-looking ones become
# numbers (so `hours=9` stays numeric across edits) except in known text
# fields -- and a leading zero ("007") is text, not a number.
_TEXT_FIELDS = {"title", "gist", "parent", "branch", "origin_request", "milestone",
                "batch", "resource", "model"}
_INT_RE = re.compile(r"^-?(?:0|[1-9]\d*)$")
_FLOAT_RE = re.compile(r"^-?(?:0|[1-9]\d*)\.\d+$")


def _coerce_number(field: str, value):
    if not isinstance(value, str) or field in _TEXT_FIELDS:
        return value
    if _INT_RE.match(value):
        return int(value)
    if _FLOAT_RE.match(value):
        return float(value)
    return value


def _is_null(value) -> bool:
    """JSON ``null`` and the CLI's spelling of it ("null"/"none")."""
    return value is None or (isinstance(value, str) and value.lower() in ("null", "none"))


def _coerce_field(store: TicketStore, field: str, value):
    """Validate and normalize one ``field=value`` assignment.

    Handles both spellings of a value: the CLI's strings and JSON's own types
    (a real bool for ``requires_human``, an array for ``tags``, a number for
    ``hours``), so neither caller has to pre-convert.
    """
    if field == "priority" and value not in parser.VALID_PRIORITIES:
        raise Invalid(
            f"Invalid priority '{value}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_PRIORITIES))}"
        )

    if field == "gist":
        return _clean_gist(value)

    if field == "effort":
        if _is_null(value):
            return None
        if value not in parser.VALID_EFFORTS:
            raise Invalid(
                f"Invalid effort '{value}'. Must be one of: "
                f"{', '.join(sorted(parser.VALID_EFFORTS))}"
            )

    if field == "model_tier":
        if _is_null(value):
            return None
        if value not in parser.VALID_MODEL_TIERS:
            raise Invalid(
                f"Invalid model_tier '{value}'. Must be one of: "
                f"{', '.join(sorted(parser.VALID_MODEL_TIERS))}"
            )

    if field == "model":
        # Any name: providers and versions change, and whatever starts the
        # worker resolves it. llpm only keeps it (TASK-032).
        if _is_null(value):
            return None
        if not isinstance(value, str):
            raise Invalid(f"Invalid model {value!r}. It is the name of a model, as text.")
        return value.strip() or None

    if field == "tags":
        return _as_list(None if _is_null(value) else value)

    if field == "requires_human":
        if isinstance(value, bool):
            return value
        if _is_null(value):
            return False
        return str(value).lower() in ("true", "yes", "1")

    if _is_null(value):
        return None

    value = _coerce_number(field, value)

    if field == "parent" and not store.exists(str(value)):
        raise Invalid(f"Parent ticket '{value}' not found.")

    return value


def set_fields(
    store: TicketStore,
    ticket_id: str,
    fields: dict,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """Set simple frontmatter fields -- ``llpm set`` and ``PATCH …/{id}``.

    Takes llpm's own simple fields (``SETTABLE_FIELDS``) and those the board
    declares in ``[fields]``, each checked against its declared kind. Any other
    name is refused, because nothing would ever show it (TASK-026). The
    settings are read only when a name isn't llpm's.

    Every field is validated before any is applied, so a request with one bad
    value changes nothing. Fields that belong to another command are refused
    rather than quietly redirected: ``status``, the four edge lists and
    ``awaiting`` each have their own entry point, and the provenance keys are
    the system's to write.

    Returns ``{"id", "changes": [{"field", "value", "previous"}, …]}`` -- the
    CLI prints one line per change -- plus ``"ticket"`` when asked.
    """
    if not fields:
        raise Invalid("No fields to set.")

    for field in fields:
        if field in FORBIDDEN_FIELDS:
            raise Invalid(f"Cannot set '{field}' -- managed automatically.")
        if field in FIELD_REDIRECTS:
            raise Invalid(f"Cannot set '{field}' via 'set'. {FIELD_REDIRECTS[field]}")

    declared = {} if SETTABLE_FIELDS.issuperset(fields) else declared_fields(store)
    for field in fields:
        if field in SETTABLE_FIELDS or field in declared:
            continue
        if field in RESERVED_FIELDS:
            raise Invalid(f"Cannot set '{field}' -- llpm fills it in itself.")
        own = f" It declares: {', '.join(declared)}." if declared else ""
        raise Invalid(
            f"Unknown field '{field}'. llpm's own are: {', '.join(sorted(SETTABLE_FIELDS))}. "
            f"To keep a field of the board's own, declare it in the [fields] section of the "
            f"board's settings ('llpm config' says where they are).{own}"
        )

    ref, fm, body = read_ticket(store, ticket_id)

    # A mirrored ticket's title and parent are the tracker's (FEAT-017).
    if fm.get("tracker"):
        for field in fields:
            if field in tracker_mod.TRACKER_OWNED:
                raise Invalid(
                    f"Cannot set '{field}' on {fm['id']}: the '{fm['tracker']}' tracker owns "
                    f"it. Change it there, then run 'llpm pull'."
                )

    changes = [
        {"field": field,
         "value": (_coerce_own_field(field, value, declared[field]) if field in declared
                   else _coerce_field(store, field, value)),
         "previous": fm.get(field)}
        for field, value in fields.items()
    ]

    # A local ticket's handle follows its title, on a board that has handles.
    aliases = None
    if "title" in fields and not fm.get("tracker") and tracker_of(store) is not None:
        aliases = _local_aliases(store, str(fields["title"]), own_id=fm["id"])

    for change in changes:
        fm[change["field"]] = change["value"]
    if aliases is not None:
        fm.pop("aliases", None)
        if aliases:
            fm["aliases"] = aliases
    fm["updated"] = today or _today()
    write_ticket(store, ref, fm, body)

    result = {"id": fm["id"], "changes": changes}
    if include_ticket:
        result["ticket"] = ticket_dict(store, ref, fm, body=body)
    return result


# -- Several tickets in one call (TASK-030) ----------------------------------

class _HeldWrites:
    """A store whose writes wait for ``flush``, so the one-ticket functions can
    run over many tickets: one that refuses leaves nothing written, and the
    store gets them all in one ``write_many``. Reads are kept, so a ticket
    checked first and changed afterwards is still read once."""

    def __init__(self, store: TicketStore) -> None:
        self._store = store
        self._reads: dict[str, tuple | None] = {}
        self._exists: dict[str, bool] = {}
        self._held: list[tuple[Path, dict, str]] = []

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def read(self, ticket_id: str):
        key = ticket_id.upper()
        if key not in self._reads:
            try:
                self._reads[key] = self._store.read(ticket_id)
            except (ValueError, yaml.YAMLError) as e:
                raise Invalid(f"Could not read ticket '{ticket_id}': {e}") from e
        found = self._reads[key]
        if found is None:
            return None
        ref, fm, body = found
        return ref, dict(fm), body  # the callers edit the frontmatter in place

    def exists(self, ticket_id: str) -> bool:
        # One `parent=` value is checked once, not once per ticket.
        if ticket_id not in self._exists:
            self._exists[ticket_id] = self._store.exists(ticket_id)
        return self._exists[ticket_id]

    def write(self, ref: Path, fm: dict, body: str) -> None:
        self._held.append((ref, fm, body))

    def flush(self) -> None:
        held, self._held = self._held, []
        if not held:
            return
        write_many = getattr(self._store, "write_many", None)
        if write_many is not None:
            write_many(held)
        else:
            for ref, fm, body in held:
                self._store.write(ref, fm, body)


def set_status_many(
    store: TicketStore,
    ticket_ids: list[str],
    status: str,
    *,
    awaiting: str | None = None,
    commits: dict[str, list[str]] | None = None,
    today: str | None = None,
    note: str | None = None,
) -> list[dict]:
    """``set_status`` over several tickets with one store write.

    ``commits`` maps a requested id to the SHAs to record on that ticket. Every
    id and value is checked before anything is written or any tracker is told.
    A tracker takes one call per ticket, so one that refuses partway has already
    moved the earlier ones: those are written and the error names them.

    Returns ``set_status``'s answers, one per distinct ticket.
    """
    _check_status(status, awaiting)
    held = _HeldWrites(store)

    wanted: dict[str, list[str]] = {}  # ticket id -> its commits
    for ticket_id in ticket_ids:
        _ref, fm, _body = read_ticket(held, ticket_id)
        tracker = _owning_tracker(held, fm, "its status")
        if tracker is not None:
            _tracker_call(tracker.to_tracker_status, status, awaiting)
        elif note is not None:
            raise Invalid(
                f"--note is only valid on a ticket mirrored from an outside tracker, "
                f"and {fm['id']} is not one."
            )
        wanted.setdefault(str(fm["id"]), []).extend((commits or {}).get(ticket_id, []))

    results: list[dict] = []
    for ticket_id, shas in wanted.items():
        try:
            results.append(set_status(
                held, ticket_id, status, awaiting=awaiting, commits=shas,
                today=today, note=note,
            ))
        except TrackerRefused as e:
            if not results:
                raise
            held.flush()
            done = ", ".join(r["id"] for r in results)
            raise TrackerRefused(
                f"{ticket_id}: {e.__cause__}. The tracker had already accepted {done}, "
                f"so those were changed; {ticket_id} and any after it were not."
            ) from e
    held.flush()
    return results


def set_fields_many(
    store: TicketStore,
    ticket_ids: list[str],
    fields: dict,
    *,
    today: str | None = None,
) -> list[dict]:
    """``set_fields`` with the same values over several tickets, one store
    write. One unknown id or refused value changes nothing."""
    held = _HeldWrites(store)
    results: dict[str, dict] = {}
    for ticket_id in ticket_ids:
        _ref, fm, _body = read_ticket(held, ticket_id)
        if str(fm["id"]) not in results:
            results[str(fm["id"])] = set_fields(held, str(fm["id"]), fields, today=today)

    # A title that carries a handle would give it to every ticket named.
    tracker = tracker_of(store)
    if len(results) > 1 and "title" in fields and tracker is not None:
        aliases = tracker.aliases_for(str(fields["title"]))
        if aliases:
            raise Conflict(
                f"That title would give {', '.join(results)} the same handle, "
                f"'{aliases[0]}'. Nothing was changed."
            )
    held.flush()
    return list(results.values())


def archive_many(store: TicketStore, ticket_ids: list[str]) -> list[dict]:
    """Archive several tickets. All are checked, from one board load, before
    the first is moved. The store moves one ticket at a time.

    Returns ``[{"id", "name"}]``; ``name`` is the ticket's file or note name.
    """
    _begin_read_scope(store)
    board: dict[str, tuple[Path, dict]] = {}
    for ref, fm in parser.load_all_tickets(store, include_archive=True):
        key = str(fm.get("id", "")).upper()
        if key not in board or "archive" not in ref.parts:
            board[key] = (ref, fm)

    wanted: dict[str, Path] = {}
    for ticket_id in ticket_ids:
        hit = board.get(ticket_id.upper())
        if hit is None:  # an alias, an unknown id or an unreadable ticket
            try:
                ref, fm, _body = read_ticket(store, ticket_id)
            except (ValueError, yaml.YAMLError) as e:
                raise Invalid(f"Could not read ticket '{ticket_id}': {e}") from e
        else:
            ref, fm = hit
        if "archive" in ref.parts:
            raise Invalid(f"{fm['id']} is already archived. Nothing was archived.")
        if fm.get("status") not in parser.RESOLVED_STATUSES:
            raise Invalid(
                f"{fm['id']} is '{fm.get('status')}'. Only complete or closed tickets "
                f"can be archived. Nothing was archived."
            )
        wanted[str(fm["id"])] = ref

    done: list[dict] = []
    for ticket_id, ref in wanted.items():
        try:
            store.archive(ref)
        except Exception as e:
            before = ", ".join(d["id"] for d in done) or "none"
            raise ServiceError(
                f"Archiving {ticket_id} failed: {e}. Already archived: {before}."
            ) from e
        done.append({"id": ticket_id, "name": ref.name})
    return done


# -- Replacing a body (TASK-028) ---------------------------------------------

def _replace_body(
    store: TicketStore, ref: Path, fm: dict, current: str, new: str, today: str | None
) -> bool:
    """Write ``new`` as the body of an already-read ticket. False, and nothing
    written, when it is the body the ticket already has."""
    if new == current:
        return False
    if not new.strip():
        raise Invalid(
            f"The new body for {fm['id']} is empty. Nothing was changed: a body "
            f"is replaced, never cleared."
        )
    fm["updated"] = today or _today()
    write_ticket(store, ref, fm, new)
    return True


def set_body(
    store: TicketStore,
    ticket_id: str,
    body: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """Replace a ticket's whole body -- ``llpm body``, ``PUT …/{id}/body`` and
    the MCP ``set_body`` tool.

    The frontmatter is kept; only ``updated`` moves. The body of a mirrored
    ticket is llpm's (the tracker's description seeds it once), so no tracker is
    told. One read and one write; an unchanged body is not written.

    Returns ``{"id", "changed"}``, plus ``"ticket"`` when asked.
    """
    ref, fm, current = read_ticket(store, ticket_id)
    changed = _replace_body(store, ref, fm, current, body, today)
    result = {"id": fm["id"], "changed": changed}
    if include_ticket:
        result["ticket"] = ticket_dict(store, ref, fm, body=body)
    return result


# -- One ticket out to a file and back (TASK-029) ----------------------------
#
# The file is a ticket as the local-dir store keeps it on disk, plus one
# frontmatter key: a digest of the body as exported. It travels with the file,
# so the file can be copied to another machine and still tell an import whether
# the store's body moved, and whether the file was edited at all.

EXPORT_BASE_KEY = "export_base"


def _body_digest(body: str) -> str:
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def export_tickets(
    store: TicketStore, ticket_ids: list[str], *, children: bool = False
) -> list[dict]:
    """Tickets as file text -- ``llpm export``.

    With ``children``, the tickets whose ``parent`` is one of ``ticket_ids``
    (archived ones left out, as everywhere children are listed) and not the
    named tickets themselves. One read per ticket; ``children`` adds one board
    listing. Every ticket is read before anything is returned, so an unknown id
    leaves a caller with nothing half-written.

    Returns ``[{"id", "text"}]``.
    """
    if not ticket_ids:
        raise Invalid("Name at least one ticket to export.")
    found = [read_ticket(store, ticket_id) for ticket_id in ticket_ids]

    if children:
        wanted = {str(fm["id"]).upper() for _ref, fm, _body in found}
        index = children_index(parser.load_all_tickets(store, include_archive=False))
        below = sorted({str(c) for parent in wanted for c in index.get(parent, [])})
        if not below:
            raise Invalid(f"No child tickets below {', '.join(sorted(wanted))}.")
        found = [read_ticket(store, child) for child in below]

    out: dict[str, str] = {}
    for _ref, fm, body in found:
        exported = {k: v for k, v in fm.items() if k != EXPORT_BASE_KEY}
        exported[EXPORT_BASE_KEY] = _body_digest(body)
        out[str(fm["id"])] = parser.serialize_document(exported, body)
    return [{"id": ticket_id, "text": text} for ticket_id, text in out.items()]


def import_tickets(
    store: TicketStore,
    files: list[tuple[str, str]],
    *,
    force: bool = False,
    today: str | None = None,
) -> list[dict]:
    """Put exported files' bodies back on their tickets -- ``llpm import``.

    ``files`` is ``[(ticket_id, file_text)]``. Only the body is read back: the
    file's frontmatter is never applied. Its ``id`` must match the ticket, so a
    wrong file can't overwrite one, and ``export_base`` says what the body was
    at export:

    - store's body differs from that, or the file has no ``export_base``:
      ``Conflict``, unless ``force``.
    - the file was not edited: never written, even with ``force`` -- it holds
      nothing of the writer's, and writing it would undo the store's change.

    Every file is checked before any is written. One read per ticket, plus one
    write per changed body. The stores have no write precondition, so a change
    landing between that read and write is still last-writer-wins.

    Returns ``[{"id", "changed", "export_base"}]``, in the order of ``files``.
    """
    checked = []
    refused: list[str] = []
    for ticket_id, text in files:
        try:
            file_fm, new = parser.parse_text(text, source=f"the file for {ticket_id}")
        except (ValueError, yaml.YAMLError) as e:
            raise Invalid(f"Could not read the file for {ticket_id}: {e}") from e
        ref, fm, current = read_ticket(store, ticket_id)
        if str(file_fm.get("id", "")).upper() != str(fm["id"]).upper():
            raise Invalid(
                f"The file for {fm['id']} says it is '{file_fm.get('id')}'. "
                f"Nothing was written."
            )

        base = file_fm.get(EXPORT_BASE_KEY)
        write = new != current
        if write and base != _body_digest(current):
            if not force:
                refused.append(str(fm["id"]))
            elif base == _body_digest(new):
                write = False  # unedited: forcing it would only revert the store
        if write and not new.strip():
            raise Invalid(
                f"The file for {fm['id']} has an empty body. Nothing was written."
            )
        checked.append((ref, fm, current, new if write else current))

    if refused:
        raise Conflict(
            f"Nothing was written. The body of {', '.join(refused)} changed in the "
            f"store since the export (or the file has no '{EXPORT_BASE_KEY}', so "
            f"that can't be told). Export again and redo the edit, or pass --force "
            f"to overwrite the store's body with an edited file's."
        )

    # `export_base` in the answer is the digest of the body the ticket has now,
    # so the caller can stamp it into the file: the file then counts as a fresh
    # export, and a second round of edits imports without exporting again.
    return [
        {"id": fm["id"],
         "changed": _replace_body(store, ref, fm, current, new, today),
         EXPORT_BASE_KEY: _body_digest(new)}
        for ref, fm, current, new in checked
    ]


# -- Edges (TASK-019) --------------------------------------------------------
#
# Four pairs over one shape: read the ticket, validate the target, append to (or
# drop from) one frontmatter list, write. Each returns
# ``{"id", "target", "changed"}`` -- ``changed: False`` is an add that was
# already there, which is a no-op and not an error -- plus whatever extra the
# CLI needs to narrate it, plus ``"ticket"`` when the router asks.
#
# The vocabulary stays deliberately small: `blockers` (hard, intra-board IDs),
# `waits_on` (cross-board vault stems), `after` (soft precedence, never blocks),
# `serves` (epic/feature -> goal-note stems).


def _edge_result(
    store: TicketStore,
    ref: Path,
    fm: dict,
    body: str,
    target: str,
    changed: bool,
    include_ticket: bool,
    **extra,
) -> dict:
    result = {"id": fm["id"], "target": target, "changed": changed, **extra}
    if include_ticket:
        result["ticket"] = ticket_dict(store, ref, fm, body=body)
    return result


def _write_edge(store: TicketStore, ref: Path, fm: dict, body: str, today: str | None) -> None:
    fm["updated"] = today or _today()
    write_ticket(store, ref, fm, body)


def _tracker_id_of(store: TicketStore, other_id: str, fm: dict) -> str:
    """The tracker's id for the other end of a relation on a mirrored ticket.
    Both ends have to be in the tracker for it to hold the relation."""
    found = store.read(other_id)
    other = found[1] if found else {}
    if other.get("tracker") != fm.get("tracker") or not other.get("tracker_id"):
        raise Invalid(
            f"{fm['id']} is mirrored from the '{fm.get('tracker')}' tracker and "
            f"'{other_id}' is not, so the tracker cannot hold a relation between them."
        )
    return other["tracker_id"]


def blocker_add(
    store: TicketStore,
    ticket_id: str,
    blocker_id: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """Add a hard dependency. The blocker must be a real ticket on this board:
    ``blockers`` never holds free text, because ``blocked`` is derived from
    resolving each one."""
    ref, fm, body = read_ticket(store, ticket_id)
    blocker_id = resolve_id(store, blocker_id)
    upper = blocker_id.upper()

    if upper == fm["id"].upper():
        raise Invalid(f"Ticket {fm['id']} cannot block itself.")
    if not store.exists(blocker_id):
        raise Invalid(f"Ticket '{blocker_id}' not found.")

    blockers = fm.get("blockers") or []
    changed = not any(b.upper() == upper for b in blockers)
    if changed:
        tracker = _owning_tracker(store, fm, "its blockers")
        if tracker is not None:
            _tracker_call(tracker.relate, fm["tracker_id"],
                          "blocker", _tracker_id_of(store, blocker_id, fm))
        fm["blockers"] = blockers + [upper]
        _write_edge(store, ref, fm, body, today)

    return _edge_result(store, ref, fm, body, upper, changed, include_ticket)


def blocker_rm(
    store: TicketStore,
    ticket_id: str,
    blocker_id: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    ref, fm, body = read_ticket(store, ticket_id)
    blocker_id = resolve_id(store, blocker_id)
    upper = blocker_id.upper()

    blockers = fm.get("blockers") or []
    if not any(b.upper() == upper for b in blockers):
        raise NotFound(f"'{blocker_id}' is not a blocker on {fm['id']}.")

    tracker = _owning_tracker(store, fm, "its blockers")
    if tracker is not None:
        _tracker_call(tracker.relate, fm["tracker_id"],
                      "blocker", _tracker_id_of(store, blocker_id, fm), remove=True)
    fm["blockers"] = [b for b in blockers if b.upper() != upper]
    _write_edge(store, ref, fm, body, today)
    return _edge_result(store, ref, fm, body, upper, True, include_ticket)


def _after_reaches(store: TicketStore, start_id: str, target_id: str) -> bool:
    """True if following ``after`` edges from start reaches target -- the
    soft-cycle probe for ``after_add``."""
    target = target_id.upper()
    seen: set[str] = set()
    frontier = [start_id.upper()]
    while frontier:
        current = frontier.pop()
        if current == target:
            return True
        if current in seen:
            continue
        seen.add(current)
        found = store.read(current)
        if found is None:
            continue
        _, fm, _ = found
        frontier.extend(a.upper() for a in fm.get("after") or [])
    return False


def after_add(
    store: TicketStore,
    ticket_id: str,
    other_id: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """Add soft precedence -- advice to a scheduler, never a block.

    Cycles are reported (``cycle_warning``), not refused: an edge that only
    advises can't deadlock anything, and refusing would make ordering two
    tickets depend on which one you touched first.
    """
    ref, fm, body = read_ticket(store, ticket_id)
    upper = other_id.upper()

    # Soft edge, but still a real ticket reference -- same rule as blockers.
    # A self-edge is NOT refused the way a self-blocker is: it is a cycle, and
    # cycles on this edge warn (see below). Only the hard edge can deadlock.
    if not store.exists(other_id):
        raise Invalid(f"Ticket '{other_id}' not found.")

    after = fm.get("after") or []
    changed = not any(a.upper() == upper for a in after)
    cycle = False
    if changed:
        cycle = _after_reaches(store, other_id, fm["id"])
        fm["after"] = after + [upper]
        _write_edge(store, ref, fm, body, today)

    return _edge_result(store, ref, fm, body, upper, changed, include_ticket,
                        cycle_warning=cycle)


def after_rm(
    store: TicketStore,
    ticket_id: str,
    other_id: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    ref, fm, body = read_ticket(store, ticket_id)
    upper = other_id.upper()

    after = fm.get("after") or []
    if not any(a.upper() == upper for a in after):
        raise NotFound(f"{fm['id']} is not ordered after '{other_id}'.")

    fm["after"] = [a for a in after if a.upper() != upper]
    _write_edge(store, ref, fm, body, today)
    return _edge_result(store, ref, fm, body, upper, True, include_ticket)


def waits_add(
    store: TicketStore,
    ticket_id: str,
    stem: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """Add a cross-board dependency, addressed by full vault stem.

    The target's state is probed *after* the write and reported
    (``state``/``target_status``) as feedback, never as a gate: a stem that
    doesn't resolve yet is exactly the case this edge exists for.
    """
    ref, fm, body = read_ticket(store, ticket_id)
    target = stem.strip()

    # Bare ticket IDs are intra-board dependencies -- that's what blockers are.
    if parser.TICKET_ID_RE.match(target.upper()):
        raise Invalid(
            "'waits_on' holds full vault stems "
            "(e.g. repos.marginalia.llpm.features.FEAT-010). "
            "For same-board dependencies use 'llpm blocker'."
        )

    waits = fm.get("waits_on") or []
    changed = target not in waits
    state = target_status = None
    if changed:
        fm["waits_on"] = waits + [target]
        _write_edge(store, ref, fm, body, today)
        state, target_fm = parser._read_foreign(store, target)
        target_status = target_fm.get("status") if target_fm else None

    return _edge_result(store, ref, fm, body, target, changed, include_ticket,
                        state=state, target_status=target_status)


def waits_rm(
    store: TicketStore,
    ticket_id: str,
    stem: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    ref, fm, body = read_ticket(store, ticket_id)
    target = stem.strip()

    waits = fm.get("waits_on") or []
    if target not in waits:
        raise NotFound(f"{fm['id']} does not wait on '{target}'.")

    fm["waits_on"] = [w for w in waits if w != target]
    _write_edge(store, ref, fm, body, today)
    return _edge_result(store, ref, fm, body, target, True, include_ticket)


def serves_add(
    store: TicketStore,
    ticket_id: str,
    goal_stem: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    """Point an epic/feature at a goal note. Soft-validated: the stem is a
    cross-repo vault address llpm can't always resolve, so only the shape is
    checked (a ticket ID here is the common mistake)."""
    ref, fm, body = read_ticket(store, ticket_id)
    target = goal_stem.strip()

    if fm.get("type") not in parser.SERVES_TYPES:
        raise Invalid(
            f"'serves' is only valid on epics/features "
            f"({fm['id']} is a {fm.get('type')}). Tasks serve goals via their parent."
        )
    if parser.TICKET_ID_RE.match(target.upper()):
        raise Invalid(
            "'serves' holds full vault stems to goal notes "
            "(e.g. goals.unified-agent-platform), not ticket IDs. "
            "For ticket dependencies use 'llpm blocker'."
        )

    serves = fm.get("serves") or []
    changed = target not in serves
    if changed:
        fm["serves"] = serves + [target]
        _write_edge(store, ref, fm, body, today)

    return _edge_result(store, ref, fm, body, target, changed, include_ticket)


def serves_rm(
    store: TicketStore,
    ticket_id: str,
    goal_stem: str,
    *,
    today: str | None = None,
    include_ticket: bool = False,
) -> dict:
    ref, fm, body = read_ticket(store, ticket_id)
    target = goal_stem.strip()

    serves = fm.get("serves") or []
    if target not in serves:
        raise NotFound(f"{fm['id']} does not serve '{target}'.")

    fm["serves"] = [s for s in serves if s != target]
    _write_edge(store, ref, fm, body, today)
    return _edge_result(store, ref, fm, body, target, True, include_ticket)


# -- Outside trackers: comment and pull (FEAT-017) ---------------------------

def comment(store: TicketStore, ticket_id: str, text: str) -> dict:
    """Leave a comment on a mirrored ticket's card in its tracker -- ``llpm
    comment``. llpm keeps no copy: the tracker's card is where its people read."""
    text = (text or "").strip()
    if not text:
        raise Invalid("Comment text is required.")
    _ref, fm, _body = read_ticket(store, ticket_id)
    tracker = _owning_tracker(store, fm, "its comments")
    if tracker is None:
        raise Invalid(
            f"Ticket {fm['id']} is not mirrored from an outside tracker, so there is no "
            f"card to comment on. Write in its body, or in a note below it."
        )
    _tracker_call(tracker.comment, fm["tracker_id"], text)
    return {"id": fm["id"], "tracker": tracker.kind}


# What a pull compares and overwrites: the fields the tracker owns, plus the
# keys that say where the ticket lives in it. Status is handled apart (below).
_MIRROR_FIELDS = ("title", "tracker", "tracker_id", "tracker_url", "aliases",
                  "blockers", "parent")


def _mirror_norm(field: str, value):
    """Two spellings of "nothing" (absent, null, empty list) compare equal, and
    id lists compare as sets, so a pull only reports real differences."""
    if field in ("aliases", "blockers"):
        return sorted({str(v).upper() for v in (value or [])})
    if field == "parent":
        return str(value).upper() if value else None
    return value if value not in ("", [], None) else None


def pull(store: TicketStore, *, today: str | None = None, dry_run: bool = False) -> dict:
    """Bring the mirror up to date with the board's tracker -- ``llpm pull``.

    One snapshot from the tracker, one board load from the store, then a write
    per ticket that actually differs. For each task: a ticket that isn't in the
    mirror yet is created (the first pull is the backfill); on one that is, the
    tracker-owned fields are overwritten and everything else is left alone.

    Status follows the tracker only when the TRACKER's status changed since
    the last pull (``tracker_status`` remembers it). While a card sits in one
    column, llpm-side distinctions that column can't express survive: planned
    vs open, complete vs closed, an ``awaiting`` the board has no column for.

    Nothing is ever deleted: a mirrored ticket whose task is gone from the
    tracker is reported under ``missing`` and left as it is. A tracker status
    the board's table doesn't list is reported under ``warnings`` and that
    ticket's llpm status is left alone.

    Returns ``{"tracker", "tasks", "created": [ids], "updated": [{"id",
    "changes": [fields]}], "unchanged": n, "missing": [ids], "warnings": [...]}``.
    With ``dry_run`` the same report, and nothing written.
    """
    tracker = tracker_of(store)
    if tracker is None:
        raise Invalid(
            "This board has no [tracker] in .llpm/config.toml, so there is nothing to pull."
        )
    tasks = _tracker_call(tracker.snapshot)
    stamp = today or _today()

    _begin_read_scope(store)
    existing = {
        str(fm["id"]).upper(): (ref, fm)
        for ref, fm in parser.load_all_tickets(store, include_archive=True)
        if fm.get("id")
    }

    created: list[str] = []
    updated: list[dict] = []
    warnings: list[str] = []
    detached: list[str] = []
    unchanged = 0
    seen: set[str] = set()

    for task in tasks:
        tid = str(task["id"])
        key = tid.upper()
        seen.add(key)
        raw = task.get("status")
        mapped = tracker.to_llpm_status(raw)
        if mapped is None:
            warnings.append(
                f"{tid}: tracker status {raw!r} is not in [tracker.status]; "
                f"its llpm status was left alone"
            )
        want = {
            "title": task.get("title") or tid,
            "tracker": tracker.kind,
            "tracker_id": tid,
            "tracker_url": task.get("url"),
            "aliases": tracker.aliases_for(task.get("title")),
            "blockers": sorted({str(b).upper() for b in (task.get("blockers") or [])}),
            "parent": task.get("parent"),
        }

        if key not in existing:
            created.append(tid)
            if not dry_run:
                _create_mirrored(store, tracker, task, want, mapped, stamp)
            continue

        ref, fm = existing[key]
        if not fm.get("tracker"):
            # A ticket with this card's id and no `tracker:` key was detached
            # (FEAT-018): it is llpm's own now, and a pull never takes it back.
            detached.append(str(fm["id"]))
            continue
        changes = [f for f in _MIRROR_FIELDS
                   if _mirror_norm(f, fm.get(f)) != _mirror_norm(f, want[f])]
        status_moved = fm.get("tracker_status") != raw
        if status_moved:
            changes.append("status")
        if not changes:
            unchanged += 1
            continue
        updated.append({"id": str(fm["id"]), "changes": changes})
        if dry_run:
            continue

        full, body = store.read_ref(ref)
        for field in _MIRROR_FIELDS:
            if field in changes:
                full[field] = want[field]
        if status_moved:
            full["tracker_status"] = raw
            if mapped is not None:
                full["status"], awaiting = mapped
                full.pop("awaiting", None)
                if awaiting:
                    full["awaiting"] = awaiting
                if full["status"] == "complete" and not full.get("completed"):
                    full["completed"] = task.get("updated") or stamp
        full["updated"] = stamp
        write_ticket(store, ref, full, body)

    missing = sorted(
        str(fm["id"]) for key, (ref, fm) in existing.items()
        if fm.get("tracker") == tracker.kind and key not in seen
    )
    return {
        "tracker": tracker.kind, "tasks": len(tasks), "created": created,
        "updated": updated, "unchanged": unchanged, "missing": missing,
        "detached": detached, "warnings": warnings,
    }


# -- Cards and the work below them (FEAT-018) --------------------------------

# The keys that tie a mirrored ticket to its card. `aliases` stays: a detached
# ticket still answers to the T-number its title carries.
_DETACH_KEYS = ("tracker", "tracker_id", "tracker_status", "tracker_url")

# A card in one of these has been handed back to its people, or is finished.
_HANDED_BACK = {"review"} | parser.RESOLVED_STATUSES


def detach(store: TicketStore, ticket_ids: list[str], *, today: str | None = None) -> dict:
    """Make mirrored tickets llpm's own -- ``llpm detach``.

    For a card an agent wrote, on a board that is going back to holding only
    what people wrote. The ticket keeps its id, aliases, status, body, edges
    and the notes below it, and loses the keys that tie it to the tracker: llpm
    owns every field from here on, and ``llpm pull`` leaves it alone even while
    the card still exists. The tracker is not told; removing the card there is
    a person's decision.

    Every id is checked before anything is written, so a wrong id in a long
    list changes nothing. Returns ``{"detached": [ids]}``.
    """
    if not ticket_ids:
        raise Invalid("Name at least one ticket to detach.")
    found = []
    for ticket_id in ticket_ids:
        ref, fm, body = read_ticket(store, ticket_id)
        if not fm.get("tracker"):
            raise Invalid(
                f"Ticket {fm['id']} is not mirrored from an outside tracker: it is "
                f"already llpm's own. Nothing was changed."
            )
        found.append((ref, fm, body))

    stamp = today or _today()
    done = []
    for ref, fm, body in found:
        if fm["id"] in done:
            continue  # named twice (an id and its alias)
        for key in _DETACH_KEYS:
            fm.pop(key, None)
        fm["updated"] = stamp
        write_ticket(store, ref, fm, body)
        done.append(fm["id"])
    return {"detached": done}


def cards(store: TicketStore, *, include_done: bool = False) -> list[dict]:
    """Each card with the work below it -- ``llpm cards``.

    A card is a ticket mirrored from the board's tracker. Its work is every
    llpm-owned ticket below it through ``parent``, at any depth: a feature
    under a card brings its tasks along. A card below a card (the tracker's own
    subtasks) is not work; it is listed as a card of its own.

    ``state`` says what the card is owed:

    - ``unplanned``: no work below it. Nobody has picked this up.
    - ``in-flight``: some of its work is not finished.
    - ``hand-back``: all of its work is complete or closed, and the card has
      not moved to a review status or past it. Move it, with a line for its
      people (``llpm status <card> review --awaiting human-verify --note ...``).
    - ``handed-back``: all of its work is done and the card is with a person.

    Finished cards (complete, closed) are left out unless ``include_done``.
    Archived work still counts as done work; an archived card is not listed.
    A report: it writes nothing and moves no card.
    """
    board = load_board(store, include_archive=True)
    below: dict[str, list[dict]] = {}
    for t in board:
        if t.get("parent") and not t.get("tracker"):
            below.setdefault(str(t["parent"]).upper(), []).append(t)

    def work_of(card_id: str) -> list[dict]:
        out, stack, seen = [], [str(card_id).upper()], set()
        while stack:
            for child in below.get(stack.pop(), []):
                key = str(child["id"]).upper()
                if key in seen:
                    continue  # a parent cycle must not loop
                seen.add(key)
                out.append(child)
                stack.append(key)
        return sorted(out, key=lambda t: str(t["id"]))

    report = []
    for t in board:
        if not t.get("tracker") or t.get("archived"):
            continue
        status = t["effective_status"]
        if status in parser.RESOLVED_STATUSES and not include_done:
            continue
        work = work_of(t["id"])
        done = [w for w in work if w["effective_status"] in parser.RESOLVED_STATUSES]
        if not work:
            state = "unplanned"
        elif len(done) < len(work):
            state = "in-flight"
        else:
            state = "handed-back" if status in _HANDED_BACK else "hand-back"
        report.append({
            "id": t["id"],
            "title": t["title"],
            "status": status,
            "tracker": t["tracker"],
            "state": state,
            "done": len(done),
            "work": [{"id": w["id"], "type": w["type"], "title": w["title"],
                      "status": w["effective_status"]} for w in work],
        })
    return report


def _create_mirrored(store: TicketStore, tracker, task: dict, want: dict,
                     mapped: tuple[str, str | None] | None, stamp: str) -> None:
    """Write the mirror ticket for a task seen for the first time. The
    tracker's description seeds the body once; after that the body is llpm's."""
    status, awaiting = mapped if mapped is not None else ("draft", None)
    priority = task.get("priority")
    fm = {
        "id": want["tracker_id"],
        "type": tracker.default_type,
        "title": want["title"],
        "status": status,
        "priority": priority if priority in parser.VALID_PRIORITIES else "medium",
        "effort": None,
        "parent": want["parent"],
        "blockers": want["blockers"],
        "created": task.get("created") or stamp,
        "updated": task.get("updated") or stamp,
        "completed": (task.get("updated") or stamp) if status == "complete" else None,
        "tags": [],
        "managed_by": "llpm",
        "tracker": want["tracker"],
        "tracker_id": want["tracker_id"],
        "tracker_status": task.get("status"),
        "tracker_url": want["tracker_url"],
        "aliases": want["aliases"],
    }
    if awaiting:
        fm["awaiting"] = awaiting
    description = (task.get("description") or "").strip()
    body = (description + "\n\n" if description else "") + "## Worklog\n"
    filename = f"{want['tracker_id']}_{_slugify(want['title'])}.md"
    try:
        store.create_exclusive(filename, parser.serialize_document(fm, body))
    except FileExistsError:
        pass  # another pull got there first; the next one reconciles it
