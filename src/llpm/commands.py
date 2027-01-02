"""Command implementations for LLPM CLI.

Commands are printers: they resolve a store from the environment, call
``service.py`` for anything that touches ticket data, and render the result in
llpm's terminal idiom. Rules, validation and the JSON shape live in the service
so the CLI and the HTTP API (``api.py``) can't drift apart.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from datetime import date
from importlib import resources as importlib_resources
from pathlib import Path

import yaml

from . import parser, service
from . import sessions as sessions_mod
from . import tracker as tracker_mod
from .service import (
    _as_hours,
    _coerce_number,
    _merge_commits,
    _priority_key,
    _slugify,
    _split_keys,
    _TEXT_FIELDS,
)
from .service import children_index as _children_index
from .service import inject_provenance as _inject_provenance
from .service import ticket_dict as _ticket_to_dict
from .service import write_ticket as _write_ticket
from .store import LocalDirStore, MdTreeStore, TicketStore


# -- Helpers --

def _today() -> str:
    """Return today's date as YYYY-MM-DD. Mockable in tests."""
    return date.today().isoformat()


def _read_body(args) -> str | None:
    """Read body content from --body, --body-file, or stdin pipe. Returns None if no body."""
    if hasattr(args, "body") and args.body:
        return args.body

    if hasattr(args, "body_file") and args.body_file:
        return Path(args.body_file).read_text(encoding="utf-8")

    # Check for piped stdin (only if stdin is not a tty and has data)
    try:
        import select as _select
        if not sys.stdin.isatty() and _select.select([sys.stdin], [], [], 0.0)[0]:
            content = sys.stdin.read()
            if content.strip():
                return content
    except Exception:
        pass

    return None


def _find_repo_config() -> dict | None:
    """Walk upward from CWD to find .llpm/config.toml.

    Returns a config dict on success (keys: ``kind``, plus kind-specific keys,
    plus ``"config_path"``), or None if no config file was found.

    Supported kinds:
    - ``"dir"``: local filesystem store; includes ``"docs_root"`` (Path).
    - ``"mdtree"``: vault HTTP store; includes ``"base_url"`` (str),
      ``"repo_stem"`` (str), and ``"ca"`` (str path to a CA bundle, or None).

    ``"config_path"`` is the file itself. The board's settings in it
    (``[intake]`` and friends) are not read here: ``service.board_settings``
    reads them, after the board's own settings note (TASK-023).
    """
    current = Path.cwd()
    while True:
        config_path = current / ".llpm" / "config.toml"
        if config_path.exists():
            try:
                with open(config_path, "rb") as f:
                    data = tomllib.load(f)
            except Exception as e:
                print(f"Error: Failed to parse {config_path}: {e}", file=sys.stderr)
                raise SystemExit(1)

            tracker = data.get("tracker") or None  # FEAT-017: see tracker.py
            store_section = data.get("store", {})
            kind = store_section.get("kind", "dir")

            if kind == "dir":
                root_str = store_section.get("root", "./llpm")
                docs_root = (current / root_str).resolve()
                return {"kind": "dir", "docs_root": docs_root,
                        "config_path": config_path, "tracker": tracker}

            if kind == "mdtree":
                base_url = store_section.get("url")
                repo_stem = store_section.get("stem")
                if not base_url or not repo_stem:
                    print(
                        f"Error: store.kind=mdtree in {config_path} requires "
                        f"'url' and 'stem' fields.",
                        file=sys.stderr,
                    )
                    raise SystemExit(1)
                ca_str = store_section.get("ca")
                ca = None
                if ca_str:
                    # Resolve relative to the config dir; expand ~ and normalize.
                    ca = str((current / os.path.expanduser(ca_str)).resolve())
                return {
                    "kind": "mdtree",
                    "base_url": base_url,
                    "repo_stem": repo_stem,
                    "ca": ca,
                    "config_path": config_path,
                    "tracker": tracker,
                }

            print(
                f"Error: Unknown store kind {kind!r} in {config_path} "
                f"— supported: dir, mdtree",
                file=sys.stderr,
            )
            raise SystemExit(1)

        parent = current.parent
        if parent == current:
            # Reached filesystem root
            return None
        current = parent


def _resolve_store_config(args) -> dict:
    """Resolve the full store configuration.

    Resolution order for the *store location* (kind + docs_root/etc.):
    1. --docs-root flag  (forces kind=dir)
    2. LLPM_DOCS_ROOT env var  (forces kind=dir)
    3. In-repo .llpm/config.toml (walk upward from CWD)
    4. Default: ./llpm dir, kind=dir (no error — _require_initialized handles it)

    The board's settings are resolved separately from store location: branches
    1 and 2 override *where the store lives*, not which board's policy applies,
    so they still carry the discovered .llpm/config.toml (if any) as
    ``"config_path"``. This matters for the task fabric, where LLPM_DOCS_ROOT is
    the box-spawn env contract — board policy (`require_goal`, `auto_approve`)
    must not silently vanish just because the store location came from the
    env var instead of config discovery.

    A malformed/unknown-kind config found during that lookup still raises
    SystemExit (via `_find_repo_config`), even though its `[store]` table is
    about to be ignored in favor of the override — a broken config.toml
    should fail loudly, not be silently ignored just because this particular
    command happened to bypass its store section.
    """
    override_root: Path | None = None
    if hasattr(args, "docs_root") and args.docs_root:
        override_root = Path(args.docs_root).resolve()
    else:
        env = os.environ.get("LLPM_DOCS_ROOT")
        if env:
            override_root = Path(env).resolve()

    if override_root is not None:
        repo_config = _find_repo_config()
        config_path = repo_config["config_path"] if repo_config is not None else None
        # Like its settings, the board's [tracker] follows the board, not the store
        # location: a mirror kept somewhere else is still that tracker's mirror.
        tracker = repo_config.get("tracker") if repo_config is not None else None
        return {"kind": "dir", "docs_root": override_root,
                "config_path": config_path, "tracker": tracker}

    repo_config = _find_repo_config()
    if repo_config is not None:
        return repo_config

    # Default: ./llpm dir
    return {"kind": "dir", "docs_root": Path("llpm").resolve()}


def _resolve_docs_root(args) -> Path:
    """Resolve docs root from args, env var, in-repo config, or default.

    For mdtree stores returns a sentinel path (not used for file I/O).
    """
    cfg = _resolve_store_config(args)
    if cfg["kind"] == "dir":
        return cfg["docs_root"]
    # mdtree: return a non-existent sentinel path so callers don't crash
    return Path("/dev/null/mdtree-sentinel")


def _templates_source() -> Path:
    """Get path to bundled templates directory."""
    return importlib_resources.files("llpm") / "templates"


def _skills_source() -> Path:
    """Get path to bundled skills directory."""
    return importlib_resources.files("llpm") / "skills"


def _project_templates(docs_root: Path) -> Path:
    """Get path to project-local templates directory."""
    return docs_root / "templates"


def _make_store(docs_root: Path, kind: str = "dir", **kwargs) -> TicketStore:
    """Construct the ticket store for a given docs root.

    Built once per command dispatch; all ticket I/O flows through it.
    For MdTreeStore pass ``kind="mdtree"`` with ``base_url`` and ``repo_stem``
    kwargs (or use ``_make_store_from_config``).
    """
    if kind == "dir":
        return LocalDirStore(docs_root)
    if kind == "mdtree":
        return MdTreeStore(
            base_url=kwargs["base_url"],
            repo_stem=kwargs["repo_stem"],
            ca=kwargs.get("ca"),
        )
    raise SystemExit(f"Unknown store kind: {kind!r}")


def _make_store_from_config(cfg: dict) -> TicketStore:
    """Construct a TicketStore from a resolved store-config dict.

    A board with a ``[tracker]`` table gets its tracker attached here
    (``store.tracker``, FEAT-017), so every caller built from the checkout's
    config -- the CLI, ``llpm mcp``, single-board ``llpm serve`` -- writes
    through it. Building one touches no network and reads no secret; a table
    that is wrong fails here, loudly, rather than running without a tracker.
    """
    if cfg["kind"] == "dir":
        store = LocalDirStore(cfg["docs_root"])
    elif cfg["kind"] == "mdtree":
        store = MdTreeStore(
            base_url=cfg["base_url"],
            repo_stem=cfg["repo_stem"],
            ca=cfg.get("ca"),
        )
    else:
        raise SystemExit(f"Unknown store kind: {cfg['kind']!r}")
    # The fallback for a board with no settings note (service.board_settings).
    store.local_config = cfg.get("config_path")
    if cfg.get("tracker"):
        try:
            store.tracker = tracker_mod.build(cfg["tracker"])
        except tracker_mod.TrackerError as e:
            print(f"Error: {e}", file=sys.stderr)
            raise SystemExit(1) from e
    return store


def _resolve_store_and_root(args) -> tuple[TicketStore, Path]:
    """Resolve the store and docs_root from args in one call.

    Returns ``(store, docs_root)`` where ``docs_root`` is a real path for
    ``dir`` stores and a sentinel path for ``mdtree`` stores.  Also validates
    that the project is initialized (or skips the check for mdtree).
    """
    cfg = _resolve_store_config(args)
    docs_root: Path = cfg.get("docs_root", Path("/dev/null/mdtree-sentinel"))
    store = _make_store_from_config(cfg)
    _require_initialized(docs_root, store=store)
    return store, docs_root


def _require_initialized(docs_root: Path, store: TicketStore | None = None) -> None:
    """Error and exit if the project isn't initialized.

    For MdTreeStore pass the store as well — vault stores skip the local
    filesystem check (the vault is always assumed to exist).
    """
    if isinstance(store, MdTreeStore):
        return  # vault stores need no local init check
    if not (docs_root / "tickets").exists():
        print(f"Error: Not initialized. Run 'llpm init' first.", file=sys.stderr)
        raise SystemExit(1)


def _resolve_provenance(args) -> tuple[str, str | None]:
    """Resolve (origin, created_by) for a new ticket.

    Precedence: CLI flag > env var. When origin is unsignaled it is inferred:
    'agent' if a created_by id is present (harnesses set LLPM_CREATED_BY),
    else 'human' -- a bare human shell needs no configuration.
    """
    created_by = getattr(args, "created_by", None) or os.environ.get("LLPM_CREATED_BY") or None
    origin = getattr(args, "origin", None) or os.environ.get("LLPM_ORIGIN") or None
    if origin is None:
        origin = "agent" if created_by else "human"
    if origin not in parser.VALID_ORIGINS:
        print(
            f"Error: Invalid origin '{origin}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_ORIGINS))} (check LLPM_ORIGIN).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return origin, created_by


_REQUIRE_GOAL_MODES = {"off", "warn", "enforce"}


def _resolve_require_goal(store: TicketStore) -> str:
    """Resolve `[intake] require_goal` (off|warn|enforce, default "warn").

    Goal attachment is never enforced at *creation* -- ruling from Ben+fable
    (2026-08-01) overriding the original FEAT-011 spec: creation always
    succeeds for agent-origin tickets regardless of attachment. This value
    only governs the pull-based `llpm orphans`/`llpm goals` report:
    "off" mutes it for boards that don't track goals at all; "warn"
    (default) surfaces unattached agent tickets there, informational only;
    "enforce" is the same report today, but is the per-board opt-in for a
    *future* dispatcher (`llpm next`, FEAT-009) to refuse to select orphaned
    agent tickets as ready work -- "reconciler refuses to dispatch orphans,"
    not "create fails." llpm has no dispatcher yet, so "enforce" has no
    behavioral teeth in this codebase today beyond labeling the report.
    """
    with _cli_errors():
        mode = service.board_settings(store, "intake")["require_goal"]
    if mode not in _REQUIRE_GOAL_MODES:
        print(
            f"Error: Invalid [intake] require_goal '{mode}'. Must be one of: "
            f"{', '.join(sorted(_REQUIRE_GOAL_MODES))}.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return mode


def _harvest_commits(ticket_id: str) -> list[str]:
    """Full SHAs of commits in the CWD repo whose subject line mentions the
    ticket ID as a whole token, oldest first. Best-effort: no git, no repo,
    or a timeout -> [].

    This formalizes the ticket-IDs-in-commit-subjects convention: the soft
    links become durable ``commits:`` entries at review/complete time. Body
    mentions don't count -- a commit that mentions this ID only in its body
    (e.g. because it references a related ticket) is not captured; that's
    what explicit --commit is for.
    """
    try:
        result = subprocess.run(
            ["git", "log", "--all", "--format=%H%x1f%s", f"--grep={ticket_id}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    pattern = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(ticket_id)}(?![0-9])")
    shas = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or "\x1f" not in line:
            continue
        sha, subject = line.split("\x1f", 1)
        if pattern.search(subject):
            shas.append(sha)
    return shas[::-1]


def _harvest_commits_many(ticket_ids: list[str]) -> dict[str, list[str]]:
    """``_harvest_commits`` for several tickets with one ``git log``
    (TASK-030): ``{id: SHAs}``."""
    found: dict[str, list[str]] = {ticket_id: [] for ticket_id in ticket_ids}
    try:
        result = subprocess.run(
            ["git", "log", "--all", "--format=%H%x1f%s",
             *(f"--grep={ticket_id.upper()}" for ticket_id in ticket_ids)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return found
    if result.returncode != 0:
        return found
    patterns = {
        ticket_id: re.compile(rf"(?<![A-Za-z0-9-]){re.escape(ticket_id.upper())}(?![0-9])")
        for ticket_id in ticket_ids
    }
    for line in reversed(result.stdout.splitlines()):  # oldest first
        sha, separator, subject = line.strip().partition("\x1f")
        if not separator:
            continue
        for ticket_id, pattern in patterns.items():
            if pattern.search(subject):
                found[ticket_id].append(sha)
    return found


def _ids(value) -> list[str]:
    """The ticket ids argv gave: one string, or several (TASK-030)."""
    return [value] if isinstance(value, str) else list(value or [])


@contextmanager
def _cli_errors():
    """Render any service error the CLI way: one ``Error: …`` line, exit 1.

    The service raises typed errors carrying llpm's existing message text, so a
    command that becomes a service caller keeps printing exactly what it printed
    before -- and the API renders the same errors as status codes.
    """
    try:
        yield
    except service.ServiceError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from e


def _require_ticket(store: TicketStore, ticket_id: str) -> tuple[Path, dict, str]:
    """Find and parse a ticket, or exit with error."""
    with _cli_errors():
        return service.read_ticket(store, ticket_id)


def _json_out(data) -> None:
    """Print data as JSON to stdout."""
    print(json.dumps(data, indent=2, default=str))


# -- Commands --

def _label(ticket: dict) -> str:
    """What a one-line listing calls a ticket: its gist when it has one (the
    plain sentence a person reads at a glance), else its title."""
    return ticket.get("gist") or ticket["title"]


def _model_chip(ticket: dict) -> str:
    """What a one-line listing says a ticket runs on: `` [opus-5.2, heavy]``,
    the model first because it is the one to run where both are set."""
    named = [str(ticket[key]) for key in ("model", "model_tier") if ticket.get(key)]
    return f" [{', '.join(named)}]" if named else ""


def cmd_init(args) -> None:
    cfg = _resolve_store_config(args)

    # Vault stores need no local init — templates fall back to bundled.
    if cfg["kind"] == "mdtree":
        print("Vault store configured: no local init needed.")
        print("Templates fall back to bundled; run 'llpm create' directly.")
        return

    docs_root: Path = cfg["docs_root"]
    tickets_dir = docs_root / "tickets"

    if tickets_dir.exists():
        print(f"Already initialized: {docs_root}. Run 'llpm list' to see tickets.")
        return

    # Create directories
    tickets_dir.mkdir(parents=True)
    (tickets_dir / "archive").mkdir()
    print(f"Initialized llpm in {docs_root}")
    print(f"  {tickets_dir}")
    print(f"  {tickets_dir / 'archive'}")

    # Copy bundled templates to project
    templates_dst = _project_templates(docs_root)
    templates_dst.mkdir(parents=True, exist_ok=True)

    src_templates = _templates_source()
    for template_file in sorted(Path(str(src_templates)).glob("*.md")):
        dst = templates_dst / template_file.name
        if not dst.exists():
            shutil.copy2(template_file, dst)
            print(f"  {dst}")


def cmd_list(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)

    if getattr(args, "ready", False):
        _list_ready(store, args, use_json)
        return

    # The board is loaded whole (filtering is pure, and children resolve against
    # every ticket), so an empty board is still distinguishable from filters
    # that matched nothing -- two different messages in the table view.
    awaiting = getattr(args, "awaiting", None)
    older_than = getattr(args, "older_than", None)
    with _cli_errors():  # a typo costs no board load
        service.check_queue_filters(awaiting, older_than)
    with _cli_errors():
        board = service.load_board(
            store, include_archive=getattr(args, "include_archived", False)
        )
        filtered = service.filter_tickets(
            board,
            status=getattr(args, "status", None),
            type=getattr(args, "type", None),
            parent=getattr(args, "parent", None),
            tier=getattr(args, "tier", None),
            stored_status=getattr(args, "stored_status", None),
            awaiting=awaiting,
            older_than=older_than,
            today=_today(),
        )

    if use_json:
        _json_out(filtered)
        return

    if not board:
        print("No tickets found.")
        return

    if not filtered:
        print("No tickets match the filters.")
        return

    # Print table
    print(f"{'ID':<16} {'Type':<11} {'Status':<15} {'Priority':<11} Title")
    print("-" * 75)
    for t in filtered:
        tier_chip = _model_chip(t)
        print(f"{t['id']:<16} {t['type']:<11} {t['effective_status']:<15} "
              f"{t['priority']:<11} {_label(t)}{tier_chip}")


def _list_ready(store: TicketStore, args, use_json: bool) -> None:
    """``llpm list --ready``: what could be worked on now, with the facts a
    caller needs to choose (TASK-027)."""
    with _cli_errors():
        ready = service.list_tickets(
            store,
            ready=True,
            status=getattr(args, "status", None),
            type=getattr(args, "type", None),
            parent=getattr(args, "parent", None),
            tier=getattr(args, "tier", None),
            awaiting=getattr(args, "awaiting", None),
            older_than=getattr(args, "older_than", None),
            today=_today(),
        )
    if use_json:
        _json_out(ready)
        return
    if not ready:
        print("No ready tickets.")
        return
    print(f"{'ID':<16} {'Type':<11} {'Priority':<11} {'Effort':<11} Title")
    print("-" * 75)
    for t in ready:
        tier_chip = _model_chip(t)
        notes = list(t["problems"])
        if not t["after_satisfied"]:
            notes.append("after: " + ", ".join(t["after"]))
        # Shown only where it says something the Priority column does not.
        if t["top_parent"] and t["top_parent_priority"] != t["priority"]:
            notes.append(f"under {t['top_parent']}: {t['top_parent_priority']}")
        print(f"{t['id']:<16} {t['type']:<11} {t['priority']:<11} {t['effort'] or '-':<11} "
              f"{_label(t)}{tier_chip}" + (f"  ({'; '.join(notes)})" if notes else ""))


def cmd_board(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)
    tickets = parser.load_all_tickets(store, include_archive=False)
    columns = {"blocked": [], "open": [], "in-progress": [], "review": []}

    for path, fm in tickets:
        eff_status = parser.effective_status(store, fm)
        if eff_status in columns:
            columns[eff_status].append((path, fm))

    for items in columns.values():
        items.sort(key=lambda item: _priority_key(item[1]))

    if use_json:
        idx = _children_index(tickets)
        with _cli_errors():
            declared = service.declared_fields(store)
        result = []
        for col_name in ("blocked", "open", "in-progress", "review"):
            for path, fm in columns[col_name]:
                result.append(_ticket_to_dict(store, path, fm, children_by_parent=idx,
                                              declared=declared))
        _json_out(result)
        return

    for col_name in ("blocked", "open", "in-progress", "review"):
        items = columns[col_name]
        print(f"-- {col_name.upper()} ({len(items)}) --")
        if not items:
            print("  (empty)")
        else:
            for path, fm in items:
                pri = fm.get("priority", "medium")
                indicator = "!!!" if pri == "high" else " ! " if pri == "medium" else "   "
                tier_chip = _model_chip(fm)
                serves = fm.get("serves") or []
                serves_chip = f"  (serves: {', '.join(serves)})" if serves else ""
                # FEAT-012: awaiting chip, review column only -- makes review
                # a filterable set of queues (reviewer/Ben/CI-actionable)
                # without splitting it into separate board columns.
                awaiting_chip = (
                    f"  [awaiting: {fm['awaiting']}]"
                    if col_name == "review" and fm.get("awaiting") else ""
                )
                print(f"  {indicator} {fm['id']:<16} {_label(fm)}{tier_chip}{serves_chip}{awaiting_chip}")
        print()


def cmd_backlog(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)
    tickets = parser.load_all_tickets(store, include_archive=False)
    sections = {"planned": [], "draft": []}

    for path, fm in tickets:
        status = fm.get("status")
        if status in sections:
            sections[status].append((path, fm))

    if use_json:
        idx = _children_index(tickets)
        with _cli_errors():
            declared = service.declared_fields(store)
        result = []
        for section in ("planned", "draft"):
            for path, fm in sections[section]:
                result.append(_ticket_to_dict(store, path, fm, children_by_parent=idx,
                                              declared=declared))
        _json_out(result)
        return

    for section in ("planned", "draft"):
        items = sections[section]
        print(f"-- {section.upper()} ({len(items)}) --")
        if not items:
            print("  (empty)")
        else:
            print(f"  {'ID':<16} {'Type':<11} {'Priority':<11} Title")
            print(f"  {'-' * 60}")
            for path, fm in items:
                tier_chip = _model_chip(fm)
                print(f"  {fm['id']:<16} {fm['type']:<11} {fm['priority']:<11} {_label(fm)}{tier_chip}")
        print()


def cmd_show(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    if getattr(args, "json", False):
        with _cli_errors():
            _json_out(service.get_ticket(store, args.ticket_id))
        return

    # The text view prints more than the ticket dict carries (blocker titles and
    # statuses, whether `effort:` is present at all), so it renders from the
    # frontmatter the service hands back.
    path, fm, body = _require_ticket(store, args.ticket_id)
    with _cli_errors():
        own_fields = service.own_field_values(fm, service.declared_fields(store))
    eff_status = parser.effective_status(store, fm)

    print(f"ID:        {fm['id']}")
    print(f"Type:      {fm['type']}")
    print(f"Title:     {fm['title']}")
    if fm.get("gist"):
        print(f"Gist:      {fm['gist']}")
    print(f"Status:    {eff_status}")
    if fm.get("awaiting"):
        print(f"Awaiting:  {fm['awaiting']}")
    print(f"Priority:  {fm['priority']}")

    if "effort" in fm:
        print(f"Effort:    {fm['effort'] or '-'}")
    if fm.get("model_tier"):
        print(f"Tier:      {fm['model_tier']}")
    if fm.get("model"):
        print(f"Model:     {fm['model']}")
    if fm.get("requires_human"):
        print(f"Requires:  HUMAN ACTION")

    print(f"Parent:    {fm.get('parent') or '-'}")

    # Derived children
    children = parser.get_children(store, fm["id"])
    if children:
        child_ids = ", ".join(c["id"] for c in children)
        print(f"Children:  {child_ids} (derived)")
    else:
        print(f"Children:  -")

    # Blockers with details
    blockers = fm.get("blockers") or []
    if blockers:
        details = parser.get_blocker_details(store, fm)
        parts = []
        for d in details:
            tag = "[RESOLVED]" if d["resolved"] else "[BLOCKING]"
            parts.append(f"{d['id']} ({d['status']}) {tag}")
        print(f"Blockers:  {', '.join(parts)}")
    else:
        print(f"Blockers:  -")

    # Cross-board waits with resolution state
    waits_details = parser.get_waits_on_details(store, fm)
    if waits_details:
        parts = []
        for d in waits_details:
            label = d["status"] or d["state"]
            parts.append(f"{d['stem']} ({label}) {_waits_tag(d)}")
        print(f"Waits on:  {', '.join(parts)}")

    # Soft precedence -- ordering advice, never blocks
    after = fm.get("after") or []
    if after:
        print(f"After:     {', '.join(after)} (soft)")

    # Goal references (epics/features)
    serves = fm.get("serves") or []
    if serves or fm.get("type") in parser.SERVES_TYPES:
        print(f"Serves:    {', '.join(serves) if serves else '-'}")

    print(f"Created:   {fm.get('created') or '-'}")
    print(f"Updated:   {fm.get('updated') or '-'}")
    print(f"Completed: {fm.get('completed') or '-'}")

    # Provenance (FEAT-007)
    if fm.get("origin") or fm.get("created_by"):
        by = f" (by {fm['created_by']})" if fm.get("created_by") else ""
        print(f"Origin:    {fm.get('origin') or '-'}{by}")
    commits = fm.get("commits") or []
    if commits:
        print(f"Commits:   {', '.join(c[:10] for c in commits)}")

    # Mirrored from an outside tracker (FEAT-017)
    if fm.get("tracker"):
        raw = f" ({fm['tracker_status']})" if fm.get("tracker_status") else ""
        print(f"Tracker:   {fm['tracker']} {fm.get('tracker_id') or fm.get('id')}{raw}")
    if fm.get("aliases"):
        print(f"Aliases:   {', '.join(fm['aliases'])}")
    if fm.get("tracker") and fm.get("tracker_url"):
        print(f"URL:       {fm['tracker_url']}")

    tags = fm.get("tags") or []
    print(f"Tags:      {', '.join(tags) if tags else '-'}")
    # The board's own fields, under the names it declared (TASK-026).
    for name, value in own_fields.items():
        if value not in (None, "", []):
            shown = ", ".join(map(str, value)) if isinstance(value, list) else value
            print(f"{name + ':':<10} {shown}")
    location = path.resolve() if isinstance(path, Path) else path
    print(f"File:      {location}")
    # Agent sessions that touched this ticket, from the agent log index. Nothing
    # is asked or printed unless AGENTLOG_URL names one (sessions.py).
    for line in sessions_mod.show_lines([fm["id"], *(fm.get("aliases") or [])]):
        print(line)
    print()
    print(body)


def cmd_create(args) -> None:
    """Resolve the environment, call, print. The rules live in
    ``service.create_ticket``.

    Provenance inference stays here: ``LLPM_ORIGIN`` / ``LLPM_CREATED_BY`` and
    the human-by-default rule are about a *shell*, so the service is handed the
    answer rather than reaching for an environment a server doesn't have. The
    ``[intake]`` policy is the board's, and the service reads it (TASK-023).
    """
    store, docs_root = _resolve_store_and_root(args)
    origin, created_by = _resolve_provenance(args)

    with _cli_errors():
        result = service.create_ticket(
            store,
            args.ticket_type,
            args.title,
            gist=getattr(args, "gist", None),
            body=_read_body(args),
            parent=getattr(args, "parent", None),
            priority=getattr(args, "priority", None),
            effort=getattr(args, "effort", None),
            tags=getattr(args, "tags", None),
            requires_human=getattr(args, "requires_human", False),
            origin=origin,
            created_by=created_by,
            serves=getattr(args, "serves", None),
            triage=getattr(args, "triage", False),
            today=_today(),
        )

    print(f"Created {result['id']}: {result['title']}")
    if result.get("gist"):
        print(f"Gist: {result['gist']}")
    print(f"File: {result['path']}")
    if result.get("hint"):
        print(f"Hint: {result['hint']}")


def cmd_status(args) -> None:
    """Harvest, call, print. The rules live in ``service.set_status``.

    Harvesting stays here because it needs a CWD git repo: explicit --commit
    SHAs record on any status change, and auto-harvest runs at review AND
    complete, so the worker's git context is used even when someone else later
    flips complete elsewhere. The server never runs git -- it passes commits in.
    """
    store, docs_root = _resolve_store_and_root(args)

    new_status = args.new_status
    explicit = list(getattr(args, "commit", None) or [])
    auto_harvest = new_status in ("review", "complete")
    ticket_ids = _ids(args.ticket_id)
    options = dict(
        awaiting=getattr(args, "awaiting", None),
        today=_today(),
        note=getattr(args, "note", None),
    )

    if len(ticket_ids) == 1:
        harvested = _harvest_commits(ticket_ids[0].upper()) if auto_harvest else []
        with _cli_errors():
            results = [service.set_status(
                store, ticket_ids[0], new_status, commits=harvested + explicit, **options
            )]
    else:
        harvested = _harvest_commits_many(ticket_ids) if auto_harvest else {}
        commits = {t: harvested.get(t, []) + explicit for t in ticket_ids}
        with _cli_errors():
            results = service.set_status_many(
                store, ticket_ids, new_status, commits=commits, **options
            )

    for result in results:
        print(f"{result['id']}: {result['previous_status']} -> {result['status']}")
        if result["commits_captured"]:
            print(f"Captured {result['commits_captured']} commit(s) -> commits[]")


def cmd_pull(args) -> None:
    """Bring the mirror up to date with the board's outside tracker (FEAT-017).
    One line per ticket that changed; the rules live in ``service.pull``."""
    store, docs_root = _resolve_store_and_root(args)
    dry = getattr(args, "dry_run", False)

    with _cli_errors():
        result = service.pull(store, today=_today(), dry_run=dry)

    if getattr(args, "json", False):
        _json_out(result)
        return

    would = "would be " if dry else ""
    for ticket_id in result["created"]:
        print(f"{ticket_id}: {would}created")
    for item in result["updated"]:
        print(f"{item['id']}: {would}updated ({', '.join(item['changes'])})")
    for ticket_id in result["missing"]:
        print(f"{ticket_id}: no longer in the tracker (left as it is)")
    for ticket_id in result["detached"]:
        print(f"{ticket_id}: detached, llpm's own ticket; its card is still in the tracker (left as it is)")
    for warning in result["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)
    print(
        f"{result['tracker']}: {result['tasks']} tasks -- {len(result['created'])} {would}created, "
        f"{len(result['updated'])} {would}updated, {result['unchanged']} unchanged"
        + (f", {len(result['missing'])} missing" if result["missing"] else "")
        + (f", {len(result['detached'])} detached" if result["detached"] else "")
    )


def cmd_detach(args) -> None:
    """Make mirrored tickets llpm's own (FEAT-018). The rules live in
    ``service.detach``."""
    store, docs_root = _resolve_store_and_root(args)

    with _cli_errors():
        result = service.detach(store, args.ticket_ids, today=_today())

    for ticket_id in result["detached"]:
        print(f"{ticket_id}: detached; llpm owns it now, and its card was not touched")


_CARD_STATES = {
    "hand-back": "HAND BACK",
    "in-flight": "in flight",
    "handed-back": "with a person",
    "unplanned": "no work planned",
}


def cmd_cards(args) -> None:
    """Each card with the work below it (FEAT-018). The rules live in
    ``service.cards``."""
    store, docs_root = _resolve_store_and_root(args)

    with _cli_errors():
        report = service.cards(store, include_done=getattr(args, "all", False))

    if getattr(args, "json", False):
        _json_out(report)
        return
    if not report:
        print("No open cards.")
        return

    # What needs doing first: hand-backs, then work in flight, then the rest.
    order = list(_CARD_STATES)
    report.sort(key=lambda c: order.index(c["state"]))
    for card in report:
        column = (card["tracker"] or {}).get("status") or card["status"]
        line = f"{card['id']:<8} [{column}] {card['title']}"
        work = card["work"]
        if card["state"] == "unplanned":
            print(f"{line} -- no work planned")
            continue
        left = ", ".join(f"{w['id']} {w['status']}" for w in work
                         if w["status"] not in parser.RESOLVED_STATUSES)
        tail = f"{card['done']}/{len(work)} done" + (f" ({left})" if left else "")
        if card["state"] == "hand-back":
            tail = f"HAND BACK: {tail}, and the card has not moved"
        print(f"{line} -- {tail}")

    counts = {state: sum(1 for c in report if c["state"] == state) for state in order}
    print(f"{len(report)} cards: " + ", ".join(
        f"{n} {_CARD_STATES[state].lower()}" for state, n in counts.items() if n))


def cmd_comment(args) -> None:
    """Leave a comment on a mirrored ticket's card in its tracker (FEAT-017)."""
    store, docs_root = _resolve_store_and_root(args)
    text = getattr(args, "text", None) or _read_body(args)

    with _cli_errors():
        result = service.comment(store, args.ticket_id, text or "")

    print(f"{result['id']}: comment left on its {result['tracker']} card")


def cmd_set(args) -> None:
    """Parse ``field=value`` argv, call, print one line per change.

    Splitting the assignments is genuinely argv's business; every rule about
    what a field may hold -- the enums, the null spellings, numeric coercion,
    the refusals -- lives in ``service.set_fields``, which an HTTP PATCH hits
    with the same values already typed.
    """
    store, docs_root = _resolve_store_and_root(args)

    # Anything before the first field=value is another ticket id (TASK-030).
    ticket_ids, assignments = _ids(args.ticket_id), list(args.assignments)
    while any("=" in a for a in assignments) and "=" not in assignments[0]:
        ticket_ids.append(assignments.pop(0))

    fields = {}
    for assignment in assignments:
        if "=" not in assignment:
            # Legacy single-field syntax: llpm set ID field value
            print(f"Error: Use field=value syntax (e.g., 'priority=high').", file=sys.stderr)
            raise SystemExit(1)
        field, value = assignment.split("=", 1)
        fields[field.strip()] = value.strip()

    with _cli_errors():
        if len(ticket_ids) == 1:
            results = [service.set_fields(store, ticket_ids[0], fields, today=_today())]
        else:
            results = service.set_fields_many(store, ticket_ids, fields, today=_today())

    for result in results:
        for change in result["changes"]:
            print(f"{result['id']}: {change['field']} = {change['value']} "
                  f"(was {change['previous']})")


def cmd_body(args) -> None:
    """Replace a ticket's body from ``--file`` or stdin (TASK-028). The same
    input rules as ``create --body-file``; the rest is ``service.set_body``."""
    store, docs_root = _resolve_store_and_root(args)

    try:
        body = _read_body(args)
    except (OSError, UnicodeDecodeError) as e:
        print(f"Error: Could not read the body file: {e}", file=sys.stderr)
        raise SystemExit(1) from e
    if body is None:
        print("Error: No body given. Pass --file PATH, or pipe it on stdin.", file=sys.stderr)
        raise SystemExit(1)

    with _cli_errors():
        result = service.set_body(store, args.ticket_id, body, today=_today())

    if result["changed"]:
        print(f"{result['id']}: body replaced")
    else:
        print(f"{result['id']}: body unchanged")


# The name `export` gives a file in a folder: a ticket ID and nothing else.
_EXPORT_NAME_RE = re.compile(r"^[A-Za-z]+-\d+$")


def _read_verbatim(path: Path) -> str:
    """A file's text with its line endings left alone, so an unedited export
    compares equal to the body it came from."""
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def cmd_export(args) -> None:
    """Write tickets out as files (TASK-029). One ticket goes to the file named
    by ``--to``; several, ``--children``, or an existing folder get one
    ``<ID>.md`` each. The content is ``service.export_tickets``."""
    store, docs_root = _resolve_store_and_root(args)
    target = Path(args.to)
    folder = (args.children or len(args.ticket_ids) > 1 or target.is_dir()
              or args.to.endswith(("/", os.sep)))
    if folder and target.exists() and not target.is_dir():
        print(f"Error: '{args.to}' is a file; several tickets need a folder.", file=sys.stderr)
        raise SystemExit(1)

    with _cli_errors():
        exported = service.export_tickets(store, args.ticket_ids, children=args.children)

    try:
        (target if folder else target.parent).mkdir(parents=True, exist_ok=True)
        for item in exported:
            path = target / f"{item['id']}.md" if folder else target
            path.write_text(item["text"], encoding="utf-8", newline="")
            print(f"{item['id']} -> {path}")
    except OSError as e:
        print(f"Error: Could not write the export: {e}", file=sys.stderr)
        raise SystemExit(1) from e


_EXPORT_BASE_LINE_RE = re.compile(rf"^{service.EXPORT_BASE_KEY}:.*$", re.MULTILINE)


def _restamp(path: Path, text: str, digest: str) -> None:
    """Set the file's ``export_base`` to the body the ticket has after an
    import, so the file is as good as a fresh export and the next round of edits
    imports too. Only that one frontmatter line is touched; a file without the
    key (imported with --force) is left as it is."""
    if not text.startswith("---"):
        return
    end = text.find("\n---", 3)
    if end == -1:
        return
    head = _EXPORT_BASE_LINE_RE.sub(f"{service.EXPORT_BASE_KEY}: {digest}", text[:end], count=1)
    if head != text[:end]:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(head + text[end:])


def _files_to_import(source: Path) -> list[tuple[str, str, Path]]:
    """``(ticket_id, text, path)`` for each ticket file in a folder: one named by a
    ticket ID, or by its own frontmatter ``id`` (a tracker's ids may have any
    shape). Anything else a worker left there, a copy of a ticket file included,
    is named on stderr and skipped, so no ticket has two files."""
    files = []
    for path in sorted(source.glob("*.md")):
        text = _read_verbatim(path)
        named_by_id = _EXPORT_NAME_RE.match(path.stem)
        if not named_by_id:
            try:
                fm, _body = parser.parse_text(text, source=path)
            except (ValueError, yaml.YAMLError):
                fm = {}
            named_by_id = str(fm.get("id", "")).upper() == path.stem.upper()
        if named_by_id:
            files.append((path.stem, text, path))
        else:
            print(f"Skipped {path.name}: not named by a ticket ID", file=sys.stderr)
    return files


def cmd_import(args) -> None:
    """Read exported files back onto their tickets (TASK-029). The rules live in
    ``service.import_tickets``."""
    store, docs_root = _resolve_store_and_root(args)
    source = Path(args.source)
    ticket_id = args.ticket_id

    error = None
    if not source.exists():
        error = f"No such file or folder: '{args.source}'."
    elif ticket_id and source.is_dir():
        error = f"'{args.source}' is a folder. Leave out the ID to import all of it."
    elif not ticket_id and not source.is_dir():
        error = f"Name the ticket: llpm import <ID> --from {args.source}"
    if error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1)

    try:
        files = ([(ticket_id, _read_verbatim(source), source)] if ticket_id
                 else _files_to_import(source))
    except (OSError, UnicodeDecodeError) as e:
        print(f"Error: Could not read the import: {e}", file=sys.stderr)
        raise SystemExit(1) from e
    if not files:
        print(f"Error: No exported tickets in '{args.source}'.", file=sys.stderr)
        raise SystemExit(1)

    with _cli_errors():
        results = service.import_tickets(
            store, [(tid, text) for tid, text, _path in files],
            force=args.force, today=_today(),
        )

    for (_tid, text, path), result in zip(files, results):
        outcome = "body imported" if result["changed"] else "nothing to import"
        print(f"{result['id']}: {outcome}")
        try:
            _restamp(path, text, result[service.EXPORT_BASE_KEY])
        except OSError as e:
            print(f"Warning: imported, but could not update {path}: {e}", file=sys.stderr)


def cmd_serves_add(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    goal_stem = args.goal_stem.strip()

    with _cli_errors():
        result = service.serves_add(store, args.ticket_id, goal_stem, today=_today())

    if not result["changed"]:
        print(f"{result['id']}: already serves '{goal_stem}'.")
        return
    print(f"{result['id']}: now serves '{goal_stem}'")


def cmd_serves_rm(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    goal_stem = args.goal_stem.strip()

    with _cli_errors():
        result = service.serves_rm(store, args.ticket_id, goal_stem, today=_today())

    print(f"{result['id']}: no longer serves '{goal_stem}'")


def cmd_after_add(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    other_id = args.after

    with _cli_errors():
        result = service.after_add(store, args.ticket_id, other_id, today=_today())

    if not result["changed"]:
        print(f"{result['id']}: already ordered after '{other_id}'.")
        return
    # Soft cycles warn, never error: the edge is advice, not a constraint.
    if result["cycle_warning"]:
        print(f"Warning: soft ordering cycle -- '{other_id}' already comes after "
              f"{result['id']}. Edge added anyway.")
    print(f"{result['id']}: now ordered after '{other_id}' (soft -- never blocks)")


def cmd_after_rm(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    other_id = args.after

    with _cli_errors():
        result = service.after_rm(store, args.ticket_id, other_id, today=_today())

    print(f"{result['id']}: no longer ordered after '{other_id}'")


def cmd_waits_add(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    target = args.on.strip()

    with _cli_errors():
        result = service.waits_add(store, args.ticket_id, target, today=_today())

    if not result["changed"]:
        print(f"{result['id']}: already waits on '{target}'.")
        return

    # Best-effort feedback on the target's current state; never fails the add.
    if result["state"] == "ok":
        print(f"{result['id']}: now waits on '{target}' "
              f"(currently: {result['target_status']})")
    elif result["state"] == "missing":
        print(f"{result['id']}: now waits on '{target}'")
        print(f"Warning: '{target}' not found in the vault -- blocking until it exists.")
    else:
        print(f"{result['id']}: now waits on '{target}' "
              f"(target status unknown from this store)")


def cmd_waits_rm(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    target = args.on.strip()

    with _cli_errors():
        result = service.waits_rm(store, args.ticket_id, target, today=_today())

    print(f"{result['id']}: no longer waits on '{target}'")


# Display tag for each waits_on resolution state ('ok' depends on resolved)
_WAITS_STATE_TAGS = {
    "missing": "[MISSING]",
    "error": "[ERROR]",
    "unavailable": "[UNKNOWN]",
}


def _waits_tag(detail: dict) -> str:
    if detail["state"] == "ok":
        return "[RESOLVED]" if detail["resolved"] else "[BLOCKING]"
    return _WAITS_STATE_TAGS[detail["state"]]


def cmd_waits_add(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    path, fm, body = _require_ticket(store, args.ticket_id)
    target = args.on.strip()

    # Bare ticket IDs are intra-board dependencies -- that's what blockers are.
    if parser.TICKET_ID_RE.match(target.upper()):
        print(
            f"Error: 'waits_on' holds full vault stems "
            f"(e.g. repos.marginalia.llpm.features.FEAT-010). "
            f"For same-board dependencies use 'llpm blocker'.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    waits = fm.get("waits_on") or []
    if target in waits:
        print(f"{fm['id']}: already waits on '{target}'.")
        return

    waits.append(target)
    fm["waits_on"] = waits
    fm["updated"] = _today()
    _write_ticket(store, path, fm, body)

    # Best-effort feedback on the target's current state; never fails the add.
    state, target_fm = parser._read_foreign(store, target)
    if state == "ok":
        print(f"{fm['id']}: now waits on '{target}' (currently: {target_fm.get('status')})")
    elif state == "missing":
        print(f"{fm['id']}: now waits on '{target}'")
        print(f"Warning: '{target}' not found in the vault -- blocking until it exists.")
    else:
        print(f"{fm['id']}: now waits on '{target}' (target status unknown from this store)")


def cmd_waits_rm(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    path, fm, body = _require_ticket(store, args.ticket_id)
    target = args.on.strip()

    waits = fm.get("waits_on") or []
    if target not in waits:
        print(f"Error: {fm['id']} does not wait on '{target}'.", file=sys.stderr)
        raise SystemExit(1)

    fm["waits_on"] = [w for w in waits if w != target]
    fm["updated"] = _today()
    _write_ticket(store, path, fm, body)
    print(f"{fm['id']}: no longer waits on '{target}'")


def cmd_waits_list(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    path, fm, body = _require_ticket(store, args.ticket_id)
    details = parser.get_waits_on_details(store, fm)

    if getattr(args, "json", False):
        _json_out({
            "id": fm["id"],
            "title": fm["title"],
            "waits_on": details,
        })
        return

    print(f"{fm['id']}: {fm['title']}")
    print()

    if not details:
        print("No cross-board waits.")
        return

    print("Waits on:")
    blocking = 0
    for d in details:
        tag = _waits_tag(d)
        if d["blocking"]:
            blocking += 1
        print(f"  {d['stem']:<48} {d['status'] or d['state']:<15} {tag}")

    print()
    if blocking > 0:
        print(f"Status: BLOCKED ({blocking} unresolved)")
    elif any(d["state"] == "unavailable" for d in details):
        print("Status: unknown (cross-board reads unavailable; not blocking)")
    else:
        print("Status: all waits resolved")


def cmd_blocker_add(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    blocker_id = args.blocked_by

    with _cli_errors():
        result = service.blocker_add(store, args.ticket_id, blocker_id, today=_today())

    # The id as the board spells it: an alias (T130) reads back as its ticket.
    blocker_id = result.get("target") or blocker_id
    if not result["changed"]:
        print(f"{result['id']}: already blocked by '{blocker_id}'.")
        return
    print(f"{result['id']}: now blocked by '{blocker_id}'")


def cmd_blocker_rm(args) -> None:
    store, docs_root = _resolve_store_and_root(args)
    blocker_id = args.blocked_by

    with _cli_errors():
        result = service.blocker_rm(store, args.ticket_id, blocker_id, today=_today())

    print(f"{result['id']}: removed blocker '{result.get('target') or blocker_id}'")


def cmd_blocker_list(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    path, fm, body = _require_ticket(store, args.ticket_id)

    if getattr(args, "json", False):
        details = parser.get_blocker_details(store, fm)
        _json_out({
            "id": fm["id"],
            "title": fm["title"],
            "blockers": [
                {"id": d["id"], "status": d["status"], "title": d["title"], "resolved": d["resolved"]}
                for d in details
            ],
        })
        return

    print(f"{fm['id']}: {fm['title']}")
    print()

    blockers = fm.get("blockers") or []
    if not blockers:
        print("No blockers.")
        return

    details = parser.get_blocker_details(store, fm)
    print("Blockers:")
    unresolved = 0
    for d in details:
        tag = "[RESOLVED]" if d["resolved"] else "[BLOCKING]"
        if not d["resolved"]:
            unresolved += 1
        print(f"  {d['id']:<16} {d['status']:<15} {d['title']:<30} {tag}")

    print()
    if unresolved > 0:
        print(f"Status: BLOCKED ({unresolved} unresolved)")
    else:
        print("Status: all blockers resolved")


def cmd_archive(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    archive_all = getattr(args, "all", False)
    auto_yes = getattr(args, "yes", False)

    if archive_all:
        # Find all closed/complete non-archived tickets
        tickets = parser.load_all_tickets(store, include_archive=False)
        to_archive = []
        for path, fm in tickets:
            if fm.get("status") in parser.RESOLVED_STATUSES:
                to_archive.append((path, fm))

        if not to_archive:
            print("No closed tickets to archive.")
            return

        print(f"Found {len(to_archive)} closed ticket(s) to archive:")
        for path, fm in to_archive:
            print(f"  {fm['id']}  {fm['title']}")

        if not auto_yes:
            response = input("Archive all? [y/N]: ").strip().lower()
            if response != "y":
                print("Cancelled.")
                return

        for path, fm in to_archive:
            store.archive(path)
        print(f"Archived {len(to_archive)} ticket(s).")
    else:
        ticket_ids = _ids(args.ticket_id)
        if not ticket_ids:
            print("Error: Name the ticket(s) to archive, or use --all.", file=sys.stderr)
            raise SystemExit(1)
        if len(ticket_ids) > 1:
            with _cli_errors():
                archived = service.archive_many(store, ticket_ids)
            for item in archived:
                print(f"Archived {item['id']} -> tickets/archive/{item['name']}")
            return

        path, fm, body = _require_ticket(store, ticket_ids[0])

        if fm.get("status") not in parser.RESOLVED_STATUSES:
            print(f"Error: {fm['id']} is '{fm['status']}'. Only complete or closed tickets can be archived.", file=sys.stderr)
            raise SystemExit(1)

        store.archive(path)
        print(f"Archived {fm['id']} -> tickets/archive/{path.name}")


# Notes below a ticket are meant to be spammed (dozens per worker is normal);
# the delete prompt names a few and counts the rest.
_SUBNOTE_PREVIEW = 5


def cmd_delete(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    path, fm, body = _require_ticket(store, args.ticket_id)
    ticket_id = fm["id"]
    auto_yes = getattr(args, "yes", False)

    # Find relationships
    all_tickets = parser.load_all_tickets(store, include_archive=False)
    references = []
    children_of = []

    for t_path, t_fm in all_tickets:
        if t_fm["id"] == ticket_id:
            continue
        # Check if this ticket is in someone's blockers
        t_blockers = t_fm.get("blockers") or []
        if any(b.upper() == ticket_id.upper() for b in t_blockers):
            references.append((t_fm["id"], "blockers"))
        # Check if this ticket is someone's parent
        if (t_fm.get("parent") or "").upper() == ticket_id.upper():
            children_of.append(t_fm["id"])

    print(f"{ticket_id}: {fm['title']}")
    print()

    if references or children_of:
        print("WARNING: This ticket is referenced by:")
        for ref_id, ref_field in references:
            print(f"  - {ref_id} {ref_field} list")
        for child_id in children_of:
            print(f"  - {child_id} has this as parent")
        print()
        print("Deleting will:")
        for ref_id, ref_field in references:
            print(f"  - Remove {ticket_id} from {ref_id}'s {ref_field}")
        for child_id in children_of:
            print(f"  - Orphan {child_id} (parent will become null)")
        print()

    subnotes = parser.get_subnotes(store, path)
    if subnotes:
        print(f"Deleting will also remove {len(subnotes)} note(s) below this ticket:")
        for name in subnotes[:_SUBNOTE_PREVIEW]:
            print(f"  - {name}")
        if len(subnotes) > _SUBNOTE_PREVIEW:
            print(f"  ... and {len(subnotes) - _SUBNOTE_PREVIEW} more")
        print()

    if not auto_yes:
        response = input("Delete? [y/N]: ").strip().lower()
        if response != "y":
            print("Cancelled.")
            return

    # Clean up references
    for t_path, t_fm in all_tickets:
        modified = False
        if t_fm["id"] == ticket_id:
            continue

        # Remove from blockers
        t_blockers = t_fm.get("blockers") or []
        new_blockers = [b for b in t_blockers if b.upper() != ticket_id.upper()]
        if len(new_blockers) != len(t_blockers):
            t_fm["blockers"] = new_blockers
            modified = True

        # Clear parent
        if (t_fm.get("parent") or "").upper() == ticket_id.upper():
            t_fm["parent"] = None
            modified = True

        if modified:
            t_fm["updated"] = _today()
            # The board load carries no bodies; read the one ticket being
            # rewritten so its body goes back untouched. A delete touches a
            # handful of referencing tickets, so this is a handful of reads --
            # not one per ticket on the board, which is what it replaced.
            _, t_body = store.read_ref(t_path)
            _write_ticket(store, t_path, t_fm, t_body)

    store.delete(path)
    print(f"Deleted {ticket_id}.")


TODO_BLOB = "TODO.md"


def cmd_todo(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    # Determine action
    add_text = getattr(args, "add", None)
    rm_id = getattr(args, "rm", None)
    list_todos = getattr(args, "list", False)
    interactive = getattr(args, "interactive", False)

    use_json = getattr(args, "json", False)

    if add_text:
        _todo_add(store, add_text, use_json=use_json)
    elif rm_id is not None:
        _todo_rm(store, rm_id, use_json=use_json)
    elif list_todos:
        _todo_list(store, use_json=use_json)
    elif interactive:
        _todo_interactive(store)
    else:
        # No flags -- show help hint
        print("Usage: llpm todo --add \"text\" | --rm <id> | --list | --interactive")
        print("Run 'llpm todo --help' for details.")
        raise SystemExit(1)


def _todo_parse(store: TicketStore) -> list[tuple[int, str]]:
    """Parse TODO.md, returning list of (id, text) tuples."""
    text = store.read_blob(TODO_BLOB)
    if text is None:
        return []
    items = []
    for line in text.splitlines():
        m = re.match(r"^- \((\d+)\) (.+)$", line)
        if m:
            items.append((int(m.group(1)), m.group(2)))
    return items


def _todo_write(store: TicketStore, items: list[tuple[int, str]]) -> None:
    """Write TODO.md from list of (id, text) tuples."""
    lines = [f"- ({item_id}) {text}" for item_id, text in items]
    store.write_blob(TODO_BLOB, "\n".join(lines) + "\n" if lines else "")


def _todo_next_id(items: list[tuple[int, str]]) -> int:
    """Get next stable ID (never reuses)."""
    if not items:
        return 1
    return max(item_id for item_id, _ in items) + 1


def _todo_add(store: TicketStore, text: str, *, use_json: bool = False) -> None:
    items = _todo_parse(store)
    new_id = _todo_next_id(items)
    items.append((new_id, text))
    _todo_write(store, items)
    if use_json:
        _json_out({"id": new_id, "text": text})
    else:
        print(f"({new_id}) {text}")


def _todo_rm(store: TicketStore, item_id: int, *, use_json: bool = False) -> None:
    items = _todo_parse(store)
    matching = [(i, t) for i, t in items if i == item_id]
    if not matching:
        print(f"Error: TODO ({item_id}) not found.", file=sys.stderr)
        raise SystemExit(1)
    removed_text = matching[0][1]
    items = [(i, t) for i, t in items if i != item_id]
    _todo_write(store, items)
    if use_json:
        _json_out({"id": item_id, "text": removed_text, "removed": True})
    else:
        print(f"Removed ({item_id}): {removed_text}")


def _todo_list(store: TicketStore, *, use_json: bool = False) -> None:
    items = _todo_parse(store)
    if use_json:
        _json_out([{"id": item_id, "text": text} for item_id, text in items])
        return
    if not items:
        print("TODO: empty")
        return
    print(f"TODO ({len(items)} items):")
    for item_id, text in items:
        print(f"  ({item_id}) {text}")


def _todo_interactive(store: TicketStore) -> None:
    print("TODO REPL (empty line or ctrl-d to exit):")
    count = 0
    try:
        while True:
            try:
                line = input("> ")
            except EOFError:
                break
            if not line.strip():
                break
            items = _todo_parse(store)
            new_id = _todo_next_id(items)
            items.append((new_id, line.strip()))
            _todo_write(store, items)
            print(f"  ({new_id}) {line.strip()}")
            count += 1
    except KeyboardInterrupt:
        print()
    if count:
        print(f"Added {count} item(s).")


def cmd_project(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)

    tickets = parser.load_all_tickets(store, include_archive=True)

    by_status: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for path, fm in tickets:
        eff = parser.effective_status(store, fm)
        by_status[eff] = by_status.get(eff, 0) + 1
        t = fm.get("type", "unknown")
        by_type[t] = by_type.get(t, 0) + 1

    # Discover custom types from templates (local-dir stores only; vault uses bundled)
    valid_types = sorted(parser.TYPE_PREFIXES.keys())
    templates_dir = _project_templates(docs_root)
    if templates_dir.exists():
        for tmpl in templates_dir.glob("*.md"):
            t = tmpl.stem
            if t not in valid_types:
                valid_types.append(t)
        valid_types = sorted(valid_types)

    is_vault = isinstance(store, MdTreeStore)
    root_label = store._ns if is_vault else str(docs_root)
    tickets_label = f"{root_label}/tickets" if not is_vault else f"{root_label}.tasks|features|epics|research"
    archive_label = f"{root_label}/tickets/archive" if not is_vault else f"{root_label}.archive"

    data = {
        "llpm_root": root_label,
        "tickets_dir": tickets_label,
        "archive_dir": archive_label,
        "valid_statuses": sorted(parser.VALID_STATUSES),
        "resolved_statuses": sorted(parser.RESOLVED_STATUSES),
        "valid_types": valid_types,
        "valid_priorities": sorted(parser.VALID_PRIORITIES),
        "valid_efforts": sorted(parser.VALID_EFFORTS),
        "valid_model_tiers": sorted(parser.VALID_MODEL_TIERS),
        "counts": {
            "total": len(tickets),
            "by_status": by_status,
            "by_type": by_type,
        },
    }

    if use_json:
        _json_out(data)
        return

    # Text output
    print(f"LLPM Root:    {root_label}")
    print(f"Tickets:      {tickets_label}")
    print(f"Archive:      {archive_label}")
    print(f"Total:        {len(tickets)}")
    print()
    print("By status:")
    for s, count in sorted(by_status.items()):
        print(f"  {s:<15} {count}")
    print()
    print("By type:")
    for t, count in sorted(by_type.items()):
        print(f"  {t:<15} {count}")


def cmd_goals(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)
    rollup = parser.get_goal_rollup(store)

    if use_json:
        _json_out(rollup)
        return

    if not rollup:
        print("No 'type: goal' notes found.")
        return

    for g in rollup:
        tag = "[stamped]" if g["stamped"] else "[draft -- proposal, not binding]"
        print(f"== {g['stem']}  {tag} ==")
        print(f"{g['title']}")
        if g["serving"]:
            parts = [f"{s['id']} ({s['status']})" for s in g["serving"]]
            print(f"  Serving (this board): {', '.join(parts)}")
        else:
            print(f"  Serving (this board): (none)")
        if g["total"]:
            counts_str = " ".join(f"{k}={v}" for k, v in sorted(g["counts"].items()))
            print(f"  {counts_str}  done={g['done']}/{g['total']} ({g['pct_done']}%)")
        if g["unplanned_gap"]:
            print(f"  [UNPLANNED GAP] no workable serving tickets -- plan with Ben, don't freelance")
        print()

    gaps = [g for g in rollup if g["unplanned_gap"]]
    print(f"-- {len(gaps)} unplanned gap(s) --")
    for g in gaps:
        print(f"  {g['stem']}  {g['title']}")


def cmd_orphans(args) -> None:
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)
    mode = _resolve_require_goal(store)

    if mode == "off":
        if use_json:
            _json_out({"require_goal": mode, "orphans": []})
        else:
            print('Goal-attachment tracking is off for this board ([intake] require_goal = "off").')
        return

    orphans = parser.get_orphans(store)

    if use_json:
        _json_out({"require_goal": mode, "orphans": orphans})
        return

    if not orphans:
        print("No orphaned agent-created tickets.")
        return

    consequence = (
        "NOT dispatch-eligible once llpm next enforces this (FEAT-009)" if mode == "enforce"
        else "informational only, does not block anything yet"
    )
    print(f"-- {len(orphans)} orphaned agent-created ticket(s) (require_goal={mode}: {consequence}) --")
    for o in orphans:
        by = f"  (created_by: {o['created_by']})" if o.get("created_by") else ""
        print(f"  {o['id']:<12} {o['title']}  [{o['status']}]{by}")


def cmd_config(args) -> None:
    """The board's settings in force and where each came from; ``push`` copies
    the local file's into the board's settings note (TASK-023)."""
    store, docs_root = _resolve_store_and_root(args)
    use_json = getattr(args, "json", False)

    if getattr(args, "config_action", None) == "push":
        with _cli_errors():
            result = service.push_settings(store)
        if use_json:
            _json_out(result)
            return
        names = ", ".join(f"[{s}]" for s in result["sections"])
        print(f"Wrote {names} to {result['note']}")
        print("The note is what counts from now on: those sections of the local file are no longer read.")
        return

    with _cli_errors():
        report = service.describe_settings(store)
    if use_json:
        _json_out(report)
        return

    if report["note"]:
        print(f"Note:        {report['note']}" + ("" if report["note_exists"] else " (none yet)"))
    print(f"Local file:  {report['local_file'] or '(none)'}")
    sources = {"note": "from the note", "local": "from the local file", "default": "default"}
    section = None
    for s in report["settings"]:
        if s["section"] != section:
            section = s["section"]
            print()
            print(f"[{section}]")
            if section in report["shadowed"]:
                print("  (the local file has this section too; the note wins)")
        unknown = "" if s["known"] else "; not a setting llpm knows, ignored"
        value = json.dumps(s["value"], ensure_ascii=False, default=str)
        print(f"  {s['key']} = {value}  ({sources[s['source']]}{unknown})")


def cmd_lint(args) -> None:
    """Dispatch-readiness report -- a pull-based check in the `orphans` mould.

    Never a create-time or status-time failure: `llpm status <ID> open` still
    succeeds on a ticket with no acceptance criteria. A planner or bridge runs
    this *before* handing a ticket to a worker; `--strict` is the exit code a
    script gates on.
    """
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)
    ids = list(getattr(args, "ids", None) or [])
    status = getattr(args, "status", None) or "open"
    if status == "all":
        status = None

    with _cli_errors():
        report = service.lint_tickets(store, ids=ids, status=status)

    if use_json:
        _json_out(report)
    elif not report:
        print("No problems.")
    else:
        scope = "ticket(s)" if ids else f"'{status}' ticket(s)" if status else "ticket(s)"
        print(f"-- {len(report)} {scope} with dispatch problems --")
        for r in report:
            keys = f" ({', '.join(r['undeclared'])})" if r.get("undeclared") else ""
            print(f"  {r['id']:<12} {r['title']}  [{r['status']}]  {', '.join(r['problems'])}{keys}")
        print()
        for code in parser.DISPATCH_PROBLEMS:
            if any(code in r["problems"] for r in report):
                print(f"  {code:<16} {parser.DISPATCH_PROBLEMS[code]}")

    # Exit 0 always, so a report is never mistaken for a failure -- unless the
    # caller asked for the opposite, which is the only reason --strict exists.
    if getattr(args, "strict", False) and report:
        raise SystemExit(1)


def cmd_next(args) -> None:
    """One ordering over the ready tickets (FEAT-009, TASK-027).

    A selector, not a claim: it prints what to work on next and changes
    nothing, so `llpm status <ID> in-progress` is still the claim (and still
    not compare-and-swap -- see the llpm-loop skill).
    """
    store, docs_root = _resolve_store_and_root(args)

    use_json = getattr(args, "json", False)

    with _cli_errors():
        report = service.next_report(
            store,
            type=getattr(args, "type", None),
            tier=getattr(args, "tier", None),
            limit=getattr(args, "limit", 1),
        )
    picked = report["tickets"]

    if use_json:
        _json_out(picked)
        return

    if not picked:
        print("No ready tickets.")
        if report["held_back"]:
            print(f"Held back, of {report['open']} open (one ticket can have several reasons):")
            for code, count in report["held_back"].items():
                print(f"  {code:<16} {count:>4}  {parser.DISPATCH_PROBLEMS[code]}")
            print("See them all with 'llpm list --ready'.")
        return

    print(f"{'ID':<16} {'Type':<11} {'Priority':<11} {'Effort':<11} Title")
    print("-" * 75)
    for t in picked:
        tier_chip = _model_chip(t)
        print(f"{t['id']:<16} {t['type']:<11} {t['priority']:<11} "
              f"{t['effort'] or '-':<11} {_label(t)}{tier_chip}")


# -- serve (FEAT-015) --

# FastAPI and uvicorn are an optional extra: the core install stays pyyaml-only,
# so `llpm --help` (and every other command) works without them. Nothing outside
# cmd_serve imports llpm.api.
_SERVE_EXTRA_HINT = (
    "Error: 'llpm serve' needs the optional API extra -- install it with "
    "`uv tool install --editable '.[api]'`, `uv sync --extra api` in a checkout, "
    "or `pip install 'llpm[api]'`."
)

# A board name becomes a vault stem segment, so keep it to segment-safe
# characters rather than letting a request address arbitrary parts of the vault.
_BOARD_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

SERVE_DEFAULT_HOST = "127.0.0.1"
SERVE_DEFAULT_PORT = 8787


def _board_name(cfg: dict) -> str:
    """The name a board answers to over HTTP.

    For a vault store that is its repo stem, so this repo's board is served at
    ``/llpm/tickets`` -- the same name its stems already use. For a local dir it
    is the directory holding the docs root (``…/<repo>/llpm`` -> ``<repo>``).
    """
    if cfg["kind"] == "mdtree":
        return cfg["repo_stem"]
    return cfg["docs_root"].parent.name or "board"


def _serve_stores(args) -> tuple[callable, callable, str]:
    """Wire ``llpm serve`` to its board(s): ``(store_for, boards, label)``.

    Without ``--vault``: the single board from the usual config discovery,
    served under its own name; any other repo in the path is a 404. With
    ``--vault``: every board in that vault, one store cached per repo -- the
    cache is the point, since a store rebuilt per request throws away its
    connection to the vault.
    """
    cfg = _resolve_store_config(args)
    vault = getattr(args, "vault", None)

    if vault:
        ca = cfg.get("ca")
        cache: dict[str, TicketStore] = {}

        def store_for(repo: str) -> TicketStore:
            if not _BOARD_NAME_RE.match(repo):
                raise service.Invalid(f"Invalid board name: {repo!r}")
            if repo not in cache:
                cache[repo] = MdTreeStore(base_url=vault, repo_stem=repo, ca=ca)
            return cache[repo]

        # list_boards scans the whole vault, so the repo stem it was built with
        # is irrelevant -- this store exists only to ask that one question.
        discovery = MdTreeStore(base_url=vault, repo_stem="", ca=ca)
        return store_for, discovery.list_boards, f"every board in {vault}"

    docs_root: Path = cfg.get("docs_root", Path("/dev/null/mdtree-sentinel"))
    store = _make_store_from_config(cfg)
    _require_initialized(docs_root, store=store)
    board = _board_name(cfg)

    def store_for(repo: str) -> TicketStore:
        if repo != board:
            raise service.NotFound(
                f"No board {repo!r} on this server -- it serves {board!r}."
            )
        return store

    where = cfg["base_url"] if cfg["kind"] == "mdtree" else docs_root
    return store_for, (lambda: [board]), f"board {board!r} ({where})"


def cmd_serve(args) -> None:
    try:
        import uvicorn

        from . import api
    except ModuleNotFoundError as e:
        if e.name not in ("fastapi", "uvicorn"):
            raise
        print(_SERVE_EXTRA_HINT, file=sys.stderr)
        raise SystemExit(1)

    store_for, boards, label = _serve_stores(args)
    host = getattr(args, "host", None) or SERVE_DEFAULT_HOST
    port = getattr(args, "port", None) or SERVE_DEFAULT_PORT

    print(f"llpm serve: {label}")
    print(f"  http://{host}:{port}/boards")
    print(f"  MCP clients: POST http://{host}:{port}/<board>/mcp")
    uvicorn.run(api.make_app(store_for, boards=boards), host=host, port=port)


# -- mcp (FEAT-016) --

def _resolve_mcp_identity(args) -> tuple[str, str | None]:
    """``(origin, created_by)`` for tickets this MCP server files.

    Same precedence as the CLI -- flag, then env -- with one deliberate
    difference: an MCP client is an agent, so ``origin`` defaults to ``agent``
    instead of being inferred from whether a ``created_by`` id happens to be
    set. ``created_by`` may still come back None: the client names itself in the
    handshake, and ``mcp.Session`` falls back to that.
    """
    created_by = getattr(args, "created_by", None) or os.environ.get("LLPM_CREATED_BY") or None
    origin = getattr(args, "origin", None) or os.environ.get("LLPM_ORIGIN") or "agent"
    if origin not in parser.VALID_ORIGINS:
        print(
            f"Error: Invalid origin '{origin}'. Must be one of: "
            f"{', '.join(sorted(parser.VALID_ORIGINS))} (check LLPM_ORIGIN).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return origin, created_by


def cmd_mcp(args) -> None:
    """Serve this board to one MCP client over stdio.

    Stdout belongs to the protocol from here on, so the banner goes to stderr --
    MCP clients show that stream in their logs. The board is whichever one the
    usual config discovery finds, and the store lives for the whole session
    (the read scope that keeps that honest is `service._begin_read_scope`).

    Unlike `serve`, this needs no extra: `llpm.mcp` is stdlib + the service
    layer, so the pyyaml-only install can hand an agent the full tool surface.
    """
    from . import mcp

    cfg = _resolve_store_config(args)
    docs_root: Path = cfg.get("docs_root", Path("/dev/null/mdtree-sentinel"))
    store = _make_store_from_config(cfg)
    _require_initialized(docs_root, store=store)

    origin, created_by = _resolve_mcp_identity(args)
    session = mcp.Session(
        store,
        created_by=created_by,
        origin=origin,
    )

    where = cfg["base_url"] if cfg["kind"] == "mdtree" else docs_root
    print(
        f"llpm mcp: board {_board_name(cfg)!r} ({where}) -- "
        f"{len(mcp.TOOLS)} tools on stdio",
        file=sys.stderr,
    )
    mcp.serve_stdio(session)


def cmd_skills(args) -> None:
    """List, show, or install bundled Claude skills."""
    skills_dir = _skills_source()
    skills_path = Path(str(skills_dir))

    available = sorted(p.stem for p in skills_path.glob("*.md"))

    show_name = getattr(args, "show", None)
    install_name = getattr(args, "install", None)

    if show_name:
        if show_name not in available:
            print(f"Error: Skill '{show_name}' not found. Available: {', '.join(available)}", file=sys.stderr)
            raise SystemExit(1)
        content = (skills_path / f"{show_name}.md").read_text(encoding="utf-8")
        print(content)

    elif install_name:
        if install_name not in available:
            print(f"Error: Skill '{install_name}' not found. Available: {', '.join(available)}", file=sys.stderr)
            raise SystemExit(1)

        # Install to .claude/commands/ relative to cwd (or docs_root parent)
        install_dir = Path(".claude/commands").resolve()
        install_dir.mkdir(parents=True, exist_ok=True)
        dst = install_dir / f"{install_name}.md"

        src = skills_path / f"{install_name}.md"
        shutil.copy2(src, dst)
        print(f"Installed skill '{install_name}' to {dst}")

    else:
        # List available skills
        if not available:
            print("No skills available.")
            return
        print("Available skills:")
        for name in available:
            # Read first non-empty, non-heading line as description
            content = (skills_path / f"{name}.md").read_text(encoding="utf-8")
            first_heading = ""
            for line in content.splitlines():
                if line.startswith("# "):
                    first_heading = line[2:].strip()
                    break
            print(f"  {name:<25} {first_heading}")
        print()
        print("Usage:")
        print("  llpm skills --show <name>      Print skill content to stdout")
        print("  llpm skills --install <name>    Install to .claude/commands/")
