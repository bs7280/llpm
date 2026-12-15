"""Kaneo as an llpm tracker (FEAT-017): ``[tracker] kind = "kaneo"``.

Kaneo has a REST API and no CLI, so it gets a class rather than the command
kind. Stdlib only (``urllib``), like the rest of core. Routes and field names
were read from Kaneo's source at commit 12396e36 (2026-12-14), not from docs.

::

    [tracker]
    kind = "kaneo"
    url = "https://board.example.com"
    project = "DS"                   # the project's key: the "DS" of DS-12
    api_key_env = "KANEO_API_KEY"    # NAME of the variable holding the API key
    # workspace = "my-workspace"     # slug or id; only needed when the key sees several
    alias_pattern = "^(T\\\\d+)\\\\b"    # optional: a card titled "T130 ..." answers to T130

    [tracker.status]                 # column (name or slug) -> llpm status
    "To Do" = "open"
    "In Progress" = "in-progress"
    "In Review" = "review"
    "Done" = "complete"

A tracker status is a column's **slug** (``in-progress``), which is what
Kaneo stores on a task and what survives a column being renamed. The table
may name columns either way; ``tracker_status`` on a ticket is the slug.
``planned`` and ``archived`` are Kaneo's two statuses that are not columns.

One snapshot is a handful of requests (tasks come 100 a page; relations and
columns are one request each). An API key is limited to 100 requests a minute.
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from .tracker import Tracker, TrackerError, _day, secret

_PRIORITY_IN = {"low": "low", "medium": "medium", "high": "high", "urgent": "high"}
_RELATION = {"blocker": "blocks", "parent": "subtask"}


def to_slug(name: str) -> str:
    """Kaneo's own column-name -> slug rule (``apps/api/src/column/to-slug.ts``)."""
    slug = unicodedata.normalize("NFKC", str(name)).lower().strip()
    slug = re.sub(r"[^\w]+", "-", slug.replace("_", "-"), flags=re.UNICODE)
    return slug.strip("-")


class KaneoTracker(Tracker):
    kind = "kaneo"
    TIMEOUT = 30

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.base = str(self.config.get("url") or "").rstrip("/")
        self.project_key = str(self.config.get("project") or "")
        if not self.base or not self.project_key:
            raise TrackerError("[tracker] kind=kaneo needs 'url' and 'project' (the project's key, e.g. \"DS\")")
        # The table may name a column by its name or its slug; compare slugs.
        self._status_in = {to_slug(raw): mapped for raw, mapped in self._status_in.items()}
        self._project: dict | None = None
        self._ids: dict[str, str] = {}  # ticket id (upper) -> Kaneo's task id

    # -- vocabulary: statuses are column slugs --------------------------------

    def to_llpm_status(self, raw):
        return None if raw is None else self._status_in.get(to_slug(raw))

    def to_tracker_status(self, status: str, awaiting: str | None = None) -> str:
        return to_slug(super().to_tracker_status(status, awaiting))

    # -- HTTP -----------------------------------------------------------------

    def _call(self, method: str, path: str, body: dict | None = None, query: dict | None = None):
        url = f"{self.base}/api{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {secret(self.config)}",
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if data is not None else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=self.TIMEOUT) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace").strip()[:200]
            if e.code == 429:
                wait = e.headers.get("Retry-After", "?")
                raise TrackerError(f"kaneo rate limit reached (retry after {wait}s)") from e
            err = TrackerError(f"kaneo {method} {path}: HTTP {e.code}: {detail or e.reason}")
            err.status = e.code
            raise err from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TrackerError(f"kaneo unreachable at {self.base}: {getattr(e, 'reason', e)}") from e
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise TrackerError(f"kaneo {method} {path}: not JSON: {raw[:80]!r}") from e

    # -- lookups --------------------------------------------------------------

    def _project_row(self) -> dict:
        """The project whose key is ``project``, found once per process."""
        if self._project is not None:
            return self._project
        wanted_ws = str(self.config.get("workspace") or "").casefold()
        wanted = self.project_key.casefold()
        hits = []
        for ws in self._call("GET", "/workspace") or []:
            if wanted_ws and wanted_ws not in (str(ws.get("id", "")).casefold(),
                                               str(ws.get("slug", "")).casefold()):
                continue
            for project in self._call("GET", "/project", query={"workspaceId": ws["id"]}) or []:
                if str(project.get("slug", "")).casefold() == wanted:
                    hits.append(project)
        if not hits:
            raise TrackerError(f"kaneo has no project with key {self.project_key!r} that this API key can read")
        if len(hits) > 1:
            raise TrackerError(
                f"kaneo has {len(hits)} projects with key {self.project_key!r}: "
                f"set [tracker] workspace to pick one"
            )
        self._project = hits[0]
        return self._project

    def _ticket(self, number) -> str:
        return f"{self._project_row()['slug']}-{number}"

    def _task_id(self, ticket_id: str) -> str:
        """Kaneo's own id for a ticket id like DS-12."""
        key = str(ticket_id).upper()
        if key not in self._ids:
            row = self._call("GET", f"/task/by-ticket-id/{urllib.parse.quote(str(ticket_id), safe='')}",
                             query={"projectId": self._project_row()["id"]})
            self._ids[key] = row["id"]
        return self._ids[key]

    # -- the five verbs -------------------------------------------------------

    def snapshot(self) -> list[dict]:
        project = self._project_row()
        rows: dict[str, dict] = {}
        page = pages = 1
        while page <= pages:
            got = self._call("GET", f"/task/tasks/{project['id']}",
                             query={"limit": 100, "page": page, "sortBy": "number"})
            data = (got or {}).get("data") or {}
            for column in data.get("columns") or []:
                for task in column.get("tasks") or []:
                    rows[task["id"]] = task
            for bucket in ("archivedTasks", "plannedTasks"):
                for task in data.get(bucket) or []:
                    rows[task["id"]] = task
            pages = int(((got or {}).get("pagination") or {}).get("totalPages") or 1)
            page += 1

        ticket_of = {tid: self._ticket(t["number"]) for tid, t in rows.items()}
        self._ids.update({ticket.upper(): tid for tid, ticket in ticket_of.items()})
        blockers: dict[str, list[str]] = {}
        parent: dict[str, str] = {}
        for rel in self._call("GET", f"/task-relation/project/{project['id']}") or []:
            src, dst = rel.get("sourceTaskId"), rel.get("targetTaskId")
            if src not in ticket_of or dst not in ticket_of:
                continue
            if rel.get("relationType") == "blocks":      # the source blocks the target
                blockers.setdefault(dst, []).append(ticket_of[src])
            elif rel.get("relationType") == "subtask":   # the source is the parent
                parent[dst] = ticket_of[src]

        tasks = []
        for tid, task in rows.items():
            tasks.append({
                "id": ticket_of[tid],
                "title": task.get("title") or "",
                "status": task.get("status"),
                "description": task.get("description"),
                "url": f"{self.base}/dashboard/workspace/{project['workspaceId']}"
                       f"/project/{project['id']}/task/{tid}",
                "blockers": sorted(blockers.get(tid, [])),
                "parent": parent.get(tid),
                "priority": _PRIORITY_IN.get(task.get("priority")),
                "created": _day(task.get("createdAt")),
                "updated": None,  # Kaneo's task reads carry no updated time
            })
        tasks.sort(key=lambda t: int(t["id"].rsplit("-", 1)[-1]))
        return tasks

    def create(self, task: dict) -> str:
        project = self._project_row()
        row = self._call("POST", f"/task/{project['id']}", body={
            "title": task.get("title") or "",
            "description": task.get("description") or "",
            "priority": task.get("priority") if task.get("priority") in ("low", "medium", "high") else "no-priority",
            "status": task.get("status"),
        })
        ticket = self._ticket(row["number"])
        self._ids[ticket.upper()] = row["id"]
        return ticket

    def set_status(self, task_id: str, status: str, note: str | None = None) -> None:
        self._call("PUT", f"/task/status/{self._task_id(task_id)}", body={"status": status})
        if note:
            self.comment(task_id, note)

    def relate(self, task_id: str, kind: str, other: str, remove: bool = False) -> None:
        relation = _RELATION.get(kind)
        if relation is None:
            raise TrackerError(f"kaneo has no relation for '{kind}'")
        mine, theirs = self._task_id(task_id), self._task_id(other)
        # In both of Kaneo's relations the OTHER task is the source: it blocks
        # this one, or it is this one's parent.
        if remove:
            for rel in self._call("GET", f"/task-relation/{mine}") or []:
                if (rel.get("relationType") == relation and rel.get("sourceTaskId") == theirs
                        and rel.get("targetTaskId") == mine):
                    self._call("DELETE", f"/task-relation/{rel['id']}")
            return
        try:
            self._call("POST", "/task-relation", body={
                "sourceTaskId": theirs, "targetTaskId": mine, "relationType": relation,
            })
        except TrackerError as e:
            # 409: Kaneo already has a relation of this type between the two, in
            # one direction or the other. Fine if it is this one; a refusal if
            # it is the reverse.
            if getattr(e, "status", None) != 409:
                raise
            same = any(
                rel.get("relationType") == relation and rel.get("sourceTaskId") == theirs
                and rel.get("targetTaskId") == mine
                for rel in self._call("GET", f"/task-relation/{mine}") or []
            )
            if not same:
                raise TrackerError(
                    f"kaneo already holds the opposite '{relation}' relation between "
                    f"{task_id} and {other}"
                ) from e

    def comment(self, task_id: str, text: str) -> None:
        self._call("POST", f"/comment/{self._task_id(task_id)}", body={"content": text[:10000]})
