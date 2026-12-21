"""Outside trackers as a write-through backend (FEAT-017).

A board whose tasks live in someone else's tracker (a Kaneo board, GitHub
issues, ...) keeps a mirror of them as ordinary llpm tickets. The split:

- The **tracker owns** a task's existence, id, title, status and the relations
  it can hold (blockers, parent). ``llpm pull`` copies those into the mirror;
  a change made through llpm goes to the tracker FIRST and reaches the mirror
  only if the tracker accepted it.
- **llpm owns** everything else on the ticket: the body, the work log, notes
  below it, model tier, effort, tags.

One owner per field, one direction per field, so there is nothing to merge and
no sync engine. People who use the tracker directly never need llpm.

**Whose are the new tickets?** (FEAT-018) ``[tracker] create`` says where
``llpm create`` puts one:

- ``"local"`` (the default): the tracker's cards are what people wrote, and
  the work is llpm's own tickets beside them. A new ticket is an ordinary llpm
  ticket (``TASK-001``) that the tracker never hears of; it names the card it
  serves as its ``parent``. Several tickets can serve one card, and a ticket
  needs none.
- ``"tracker"``: every new ticket is a card, created in the tracker first.
  For a board whose tracker really is the task list.

Two halves, kept apart on purpose:

- **Vocabulary is config.** Which tracker status is which llpm status is a
  table in ``.llpm/config.toml`` (``[tracker.status]``), because it differs per
  board, not per tracker product.
- **Transport is a small class.** Five verbs (``snapshot``, ``create``,
  ``set_status``, ``relate``, ``comment``). ``kind = "command"`` runs a command
  per verb, for trackers with a CLI; a tracker with only an HTTP API gets a
  subclass (``tracker_kaneo``). ``kind = "package.module:Class"`` loads any other.

The service layer (``service.py``) is the only caller. Core stays stdlib +
pyyaml: adapters here use ``subprocess`` and ``urllib``.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess

from . import parser


class TrackerError(Exception):
    """The tracker refused, could not be reached, or is misconfigured."""


# Frontmatter keys the mirror writes on a tracked ticket. The system's to
# write, never ``llpm set``'s.
TRACKER_FIELDS = ("tracker", "tracker_id", "tracker_status", "tracker_url", "aliases")

# Fields of a tracked ticket that only the tracker may change.
TRACKER_OWNED = ("title", "parent")

# The two relations llpm can hold that a tracker may hold too, named from the
# ticket's own side: "blocker" = the other task blocks this one, "parent" = the
# other task is this one's parent.
RELATION_KINDS = ("blocker", "parent")

# Where `llpm create` puts a new ticket on a board with a tracker (FEAT-018).
CREATE_MODES = ("local", "tracker")


class Tracker:
    """Base class: the vocabulary half, plus the five verbs to implement.

    Ids passed to and returned from the verbs are the tracker's own ticket ids
    as llpm spells them (``DS-12``): the mirror uses the tracker's id as the
    llpm id, so nothing has to map one to the other. They must look like
    ``LETTERS-digits``; an adapter for a tracker with bare numbers adds a
    prefix (``id_prefix`` on the command kind).
    """

    kind = "base"

    def __init__(self, config: dict) -> None:
        self.config = dict(config or {})
        self.default_type = self.config.get("default_type", "task")
        create = str(self.config.get("create", "local"))
        if create not in CREATE_MODES:
            raise TrackerError(
                f"[tracker] create = {create!r}: must be one of {', '.join(CREATE_MODES)}"
            )
        # True when `llpm create` makes a card; False when new tickets are
        # llpm's own and the tracker's cards are left to its people.
        self.creates_cards = create == "tracker"
        pattern = self.config.get("alias_pattern")
        try:
            self._alias_re = re.compile(pattern) if pattern else None
        except re.error as e:
            raise TrackerError(f"[tracker] alias_pattern is not a valid regex: {e}") from e

        # tracker status -> (llpm status, awaiting). "review:human-verify"
        # spells a review status with its awaiting value.
        self._status_in: dict[str, tuple[str, str | None]] = {}
        for raw, mapped in (self.config.get("status") or {}).items():
            status, _, awaiting = str(mapped).partition(":")
            awaiting = awaiting or None
            if status not in parser.VALID_STATUSES:
                raise TrackerError(
                    f"[tracker.status] maps {raw!r} to {mapped!r}: '{status}' is not an llpm "
                    f"status ({', '.join(sorted(parser.VALID_STATUSES))})"
                )
            if awaiting and (status != "review" or awaiting not in parser.VALID_AWAITING):
                raise TrackerError(
                    f"[tracker.status] maps {raw!r} to {mapped!r}: the part after ':' must be "
                    f"an awaiting value on 'review' ({', '.join(sorted(parser.VALID_AWAITING))})"
                )
            self._status_in[str(raw)] = (status, awaiting)
        # llpm status -> tracker status, where the table above doesn't say
        # (several llpm statuses folding into one column, e.g. closed = "Done").
        self._status_out: dict[str, str] = {
            str(k): str(v) for k, v in (self.config.get("status_out") or {}).items()
        }

    # -- vocabulary ----------------------------------------------------------

    def to_llpm_status(self, raw: str | None) -> tuple[str, str | None] | None:
        """``(status, awaiting)`` for a tracker status, or None if the table
        doesn't know it (a column someone added). Case and outer spaces are
        forgiven; nothing else is guessed."""
        if raw is None:
            return None
        if raw in self._status_in:
            return self._status_in[raw]
        folded = str(raw).strip().casefold()
        for key, value in self._status_in.items():
            if key.strip().casefold() == folded:
                return value
        return None

    def to_tracker_status(self, status: str, awaiting: str | None = None) -> str:
        """The tracker status for an llpm status. Explicit ``[tracker.status_out]``
        first, then the first ``[tracker.status]`` row that maps to exactly this
        ``(status, awaiting)``, then (for a review with an awaiting value the
        board has no column for) plain review."""
        key = f"{status}:{awaiting}" if awaiting else status
        if key in self._status_out:
            return self._status_out[key]
        for raw, mapped in self._status_in.items():
            if mapped == (status, awaiting):
                return raw
        if awaiting:
            return self.to_tracker_status(status)
        raise TrackerError(
            f"the tracker has no status for llpm's '{status}': add a row to "
            f"[tracker.status] or [tracker.status_out] in .llpm/config.toml"
        )

    def aliases_for(self, title: str | None) -> list[str]:
        """Other names a ticket answers to, read from its title: the first
        group of ``alias_pattern`` (the whole match when it has no group)."""
        if not (self._alias_re and title):
            return []
        m = self._alias_re.search(title)
        if not m:
            return []
        alias = (m.group(1) if m.groups() else m.group(0)) or ""
        return [alias.strip().upper()] if alias.strip() else []

    # -- transport: the five verbs -------------------------------------------

    def snapshot(self) -> list[dict]:
        """Every task in the tracker's project, normalised::

            {"id": "DS-12", "title": str, "status": <tracker status, raw>,
             "description": str | None, "url": str | None,
             "blockers": ["DS-10", ...],   # tasks that block this one
             "parent": "DS-3" | None,
             "priority": "low" | "medium" | "high" | None,
             "created": "YYYY-MM-DD" | None, "updated": "YYYY-MM-DD" | None}
        """
        raise NotImplementedError

    def create(self, task: dict) -> str:
        """Create a task from ``{"title", "description", "status" (raw),
        "priority"}`` and return the tracker's id for it."""
        raise NotImplementedError

    def set_status(self, task_id: str, status: str, note: str | None = None) -> None:
        """Move a task to a tracker status (raw). ``note`` is a line to leave
        with the move (a comment, where the tracker has them)."""
        raise NotImplementedError

    def relate(self, task_id: str, kind: str, other: str, remove: bool = False) -> None:
        """Add or remove a relation. ``kind`` is one of ``RELATION_KINDS``,
        read from ``task_id``'s side: "blocker" = ``other`` blocks it."""
        raise NotImplementedError

    def comment(self, task_id: str, text: str) -> None:
        raise NotImplementedError


# -- kind = "command" --------------------------------------------------------

class CommandTracker(Tracker):
    """Each verb is a command from ``[tracker.commands]``, an argv list with
    ``{placeholders}``. For a tracker that has a CLI.

    ::

        [tracker]
        kind = "command"
        id_prefix = "GH-"        # tracker ids are bare numbers: 12 <-> GH-12

        [tracker.commands]
        snapshot   = ["mytracker", "list", "--json"]
        create     = ["mytracker", "new", "--title", "{title}", "--body", "{description}", "--status", "{status}"]
        set_status = ["mytracker", "move", "{id}", "{status}"]
        relate     = ["mytracker", "link", "{id}", "{kind}", "{other}"]
        unrelate   = ["mytracker", "unlink", "{id}", "{kind}", "{other}"]
        comment    = ["mytracker", "comment", "{id}", "{text}"]

        [tracker.fields]         # the snapshot's JSON key for each field
        id = "number"            # (these are the defaults, by their own name)
        status = "state"

    ``snapshot`` prints a JSON array of objects (or an object with the array
    under ``[tracker.fields] list``). ``create`` prints the new id: the whole
    output when it is short, else the first match of ``[tracker.fields]
    created_id`` (a regex with one group). A verb with no command is refused,
    loudly, when something needs it. Placeholders: ``{id}`` ``{other}`` (bare,
    without the prefix), ``{status}`` ``{note}`` ``{title}`` ``{description}``
    ``{priority}`` ``{kind}`` ``{text}``. Commands run without a shell.
    """

    kind = "command"
    TIMEOUT = 120

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.commands = dict(self.config.get("commands") or {})
        self.fields = dict(self.config.get("fields") or {})
        self.id_prefix = str(self.config.get("id_prefix") or "")
        for verb, argv in self.commands.items():
            if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
                raise TrackerError(f"[tracker.commands] {verb} must be a non-empty list of strings")

    def _bare(self, task_id: str) -> str:
        task_id = str(task_id)
        if self.id_prefix and task_id.upper().startswith(self.id_prefix.upper()):
            return task_id[len(self.id_prefix):]
        return task_id

    def _full(self, bare) -> str:
        bare = str(bare).strip()
        if self.id_prefix and not bare.upper().startswith(self.id_prefix.upper()):
            return f"{self.id_prefix}{bare}"
        return bare

    def _run(self, verb: str, **values) -> str:
        argv = self.commands.get(verb)
        if not argv:
            raise TrackerError(f"[tracker.commands] has no '{verb}' command")
        filled = [_fill(a, values) for a in argv]
        try:
            res = subprocess.run(filled, capture_output=True, text=True, timeout=self.TIMEOUT)
        except FileNotFoundError as e:
            raise TrackerError(f"tracker command not found: {filled[0]}") from e
        except subprocess.TimeoutExpired as e:
            raise TrackerError(f"tracker command timed out after {self.TIMEOUT}s: {filled[0]} {verb}") from e
        if res.returncode != 0:
            said = (res.stderr.strip() or res.stdout.strip() or "no output").splitlines()[-1]
            raise TrackerError(f"tracker refused '{verb}' (exit {res.returncode}): {said}")
        return res.stdout

    def snapshot(self) -> list[dict]:
        out = self._run("snapshot")
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise TrackerError(f"tracker 'snapshot' did not print JSON: {e}") from e
        list_key = self.fields.get("list")
        if list_key:
            data = (data or {}).get(list_key)
        if not isinstance(data, list):
            raise TrackerError("tracker 'snapshot' must print a JSON array of tasks")

        def get(row: dict, field: str):
            return row.get(self.fields.get(field, field))

        tasks = []
        for row in data:
            if not isinstance(row, dict) or get(row, "id") in (None, ""):
                continue
            parent = get(row, "parent")
            tasks.append({
                "id": self._full(get(row, "id")),
                "title": str(get(row, "title") or ""),
                "status": None if get(row, "status") is None else str(get(row, "status")),
                "description": get(row, "description"),
                "url": get(row, "url"),
                "blockers": [self._full(b) for b in (get(row, "blockers") or [])],
                "parent": self._full(parent) if parent not in (None, "") else None,
                "priority": get(row, "priority"),
                "created": _day(get(row, "created")),
                "updated": _day(get(row, "updated")),
            })
        return tasks

    def create(self, task: dict) -> str:
        out = self._run(
            "create", title=task.get("title"), description=task.get("description"),
            status=task.get("status"), priority=task.get("priority"),
        ).strip()
        pattern = self.fields.get("created_id")
        if pattern:
            m = re.search(pattern, out)
            new_id = (m.group(1) if m and m.groups() else m.group(0) if m else "")
        else:
            new_id = out.splitlines()[-1].strip() if out else ""
        if not new_id or len(new_id) > 64 or " " in new_id:
            raise TrackerError(
                "tracker 'create' did not print an id; set [tracker.fields] created_id "
                f"to a regex that finds it in: {out[:120]!r}"
            )
        return self._full(new_id)

    def set_status(self, task_id: str, status: str, note: str | None = None) -> None:
        argv = self.commands.get("set_status") or []
        self._run("set_status", id=self._bare(task_id), status=status, note=note)
        if note and not any("{note}" in a for a in argv) and self.commands.get("comment"):
            self.comment(task_id, note)

    def relate(self, task_id: str, kind: str, other: str, remove: bool = False) -> None:
        self._run("unrelate" if remove else "relate",
                  id=self._bare(task_id), kind=kind, other=self._bare(other))

    def comment(self, task_id: str, text: str) -> None:
        self._run("comment", id=self._bare(task_id), text=text)


def _fill(template: str, values: dict) -> str:
    """Substitute ``{name}`` placeholders; None becomes the empty string.
    Unknown names are left as written (a literal brace in a command survives)."""
    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name not in values:
            return m.group(0)
        value = values[name]
        return "" if value is None else str(value)
    return re.sub(r"\{([a-z_]+)\}", sub, template)


def _day(value) -> str | None:
    """A date or timestamp, in whatever spelling the tracker has, as
    YYYY-MM-DD; None when there isn't one to read."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        from datetime import datetime, timezone
        seconds = value / 1000 if value > 1e11 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat()
    m = re.match(r"\d{4}-\d{2}-\d{2}", str(value))
    return m.group(0) if m else None


# -- construction ------------------------------------------------------------

_BUILTIN = {
    "command": "llpm.tracker:CommandTracker",
    "kaneo": "llpm.tracker_kaneo:KaneoTracker",
}


def build(config: dict | None) -> Tracker | None:
    """The tracker a ``[tracker]`` table describes, or None when there is none.

    ``kind`` is a built-in name or ``package.module:Class`` for one that lives
    elsewhere. A broken table raises ``TrackerError``: a board that says it has
    a tracker must not quietly run without one.
    """
    if not config:
        return None
    kind = config.get("kind")
    if not kind:
        raise TrackerError("[tracker] needs a 'kind' (command, kaneo, or package.module:Class)")
    target = _BUILTIN.get(kind, kind)
    if ":" not in target:
        raise TrackerError(
            f"unknown tracker kind {kind!r}: use one of {', '.join(sorted(_BUILTIN))} "
            f"or package.module:Class"
        )
    module_name, _, class_name = target.partition(":")
    try:
        cls = getattr(importlib.import_module(module_name), class_name)
    except (ImportError, AttributeError) as e:
        raise TrackerError(f"cannot load tracker {target!r}: {e}") from e
    tracker = cls(config)
    if not isinstance(tracker, Tracker):
        raise TrackerError(f"{target} is not an llpm Tracker")
    return tracker


def secret(config: dict, key: str = "api_key_env") -> str:
    """A credential named by the config and held by the environment: the
    config file is in source control, so it carries the variable's NAME."""
    name = config.get(key)
    if not name:
        raise TrackerError(f"[tracker] needs '{key}': the name of the environment variable holding the key")
    value = os.environ.get(str(name), "").strip()
    if not value:
        raise TrackerError(f"{name} is not set (the tracker's key; see [tracker] {key})")
    return value
