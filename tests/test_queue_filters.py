"""``list``'s review-queue filters (TASK-022): ``--awaiting``, the stored
status, ``--parent`` and ``--older-than``, on both stores, CLI and API."""

from __future__ import annotations

import json

import pytest
from test_many import NS, Vault

from llpm import commands, service
from llpm.__main__ import main
from llpm.store import LocalDirStore, MdTreeStore

TODAY = "2027-01-20"


def note(ticket_id, type="task", status="review", updated="2027-01-19", parent="null",
         awaiting=None, blockers="[]"):
    return (
        f"---\nid: {ticket_id}\ntype: {type}\ntitle: Ticket {ticket_id}\n"
        f"status: {status}\npriority: medium\neffort: small\nparent: {parent}\n"
        f"blockers: {blockers}\ncreated: '2027-01-01'\nupdated: '{updated}'\n"
        f"completed: null\ntags: []\n"
        + (f"awaiting: {awaiting}\n" if awaiting else "")
        + "---\n\nBody.\n"
    )


TICKETS = {
    "FEAT-020": note("FEAT-020", type="feature", status="open"),
    # Exactly 14 days before TODAY: not yet older than 14.
    "TASK-001": note("TASK-001", awaiting="human-verify", updated="2027-01-06",
                     parent="FEAT-020"),
    "TASK-002": note("TASK-002", awaiting="human-verify", updated="2027-01-05",
                     parent="FEAT-020"),
    "TASK-003": note("TASK-003"),  # in review, naming nothing: a reviewer's
    "TASK-004": note("TASK-004", awaiting="human-answer", blockers="['TASK-005']"),
    "TASK-005": note("TASK-005", status="open", updated="2027-01-01"),
}


@pytest.fixture(params=["dir", "mdtree"])
def store(request, tmp_path, monkeypatch):
    if request.param == "dir":
        (tmp_path / "tickets").mkdir()
        for ticket_id, text in TICKETS.items():
            (tmp_path / "tickets" / f"{ticket_id}_T.md").write_text(text)
        return LocalDirStore(tmp_path)
    buckets = {"FEAT": "features", "TASK": "tasks"}
    vault = Vault({f"{NS}.{buckets[i[:4]]}.{i}": text for i, text in TICKETS.items()})
    monkeypatch.setattr(MdTreeStore, "_send", lambda self, req: vault.send(req))
    return MdTreeStore("http://vault.test", "myrepo")


def listed(store, **filters):
    return sorted(t["id"] for t in service.list_tickets(store, today=TODAY, **filters))


@pytest.mark.parametrize("filters, expected", [
    (dict(status="review", awaiting="human-verify"), ["TASK-001", "TASK-002"]),
    (dict(awaiting="reviewer"), ["TASK-003"]),
    (dict(awaiting="human-answer,reviewer"), ["TASK-003", "TASK-004"]),
    # TASK-004 is blocked, and stored as review.
    (dict(status="review"), ["TASK-001", "TASK-002", "TASK-003"]),
    (dict(stored_status="review"), ["TASK-001", "TASK-002", "TASK-003", "TASK-004"]),
    (dict(status="blocked"), ["TASK-004"]),
    (dict(status="blocked", stored_status="review"), ["TASK-004"]),
    (dict(parent="feat-020"), ["TASK-001", "TASK-002"]),
    (dict(awaiting="human-verify", older_than=14), ["TASK-002"]),
    (dict(parent="FEAT-020", awaiting="human-verify", type="task", older_than=0),
     ["TASK-001", "TASK-002"]),
    (dict(ready=True, older_than=14), ["TASK-005"]),
    (dict(ready=True, older_than=30), []),
    (dict(ready=True, awaiting="human-verify"), []),
])
def test_filters(store, filters, expected):
    assert listed(store, **filters) == expected


@pytest.mark.parametrize("filters, message", [
    (dict(awaiting="nobody"), "'nobody'. Must be one of: deploy, human-answer"),
    (dict(awaiting="reviewer,nobody"), "'nobody'"),
    (dict(awaiting=""), "Must be one of"),
    (dict(older_than=-1), "0 or more"),
])
def test_refused(store, filters, message):
    with pytest.raises(service.Invalid, match=message):
        listed(store, **filters)


def test_api(store, monkeypatch):
    monkeypatch.setattr(service, "_today", lambda: TODAY)  # the server's day
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from llpm.api import make_router

    app = fastapi.FastAPI()
    app.include_router(make_router(lambda repo: store))
    client = TestClient(app)

    def get(query):
        return client.get(f"/demo/tickets?{query}")

    assert [t["id"] for t in get("status=review&awaiting=human-verify").json()] == [
        "TASK-001", "TASK-002"]
    assert [t["id"] for t in get("parent=FEAT-020&older_than=14").json()] == ["TASK-002"]
    refused = get("awaiting=nobody")
    assert refused.status_code == 422 and "human-verify" in refused.text


def test_cli(tmp_path, monkeypatch, capsys):
    (tmp_path / "tickets").mkdir()
    for ticket_id, text in TICKETS.items():
        (tmp_path / "tickets" / f"{ticket_id}_T.md").write_text(text)
    monkeypatch.setattr(commands, "_today", lambda: TODAY)

    def run(*argv):
        monkeypatch.setattr("sys.argv", ["llpm", "--docs-root", str(tmp_path), "list", *argv])
        main()
        return capsys.readouterr().out

    queue = ("--status", "review", "--awaiting", "human-verify")
    assert [line.split()[0] for line in run(*queue).splitlines()[2:]] == [
        "TASK-001", "TASK-002"]
    assert [t["id"] for t in json.loads(run(*queue, "--json"))] == ["TASK-001", "TASK-002"]
    old = run("--awaiting", "human-verify", "--older-than", "14", "--json")
    assert [t["id"] for t in json.loads(old)] == ["TASK-002"]
    ready = run("--ready", "--older-than", "14", "--json")
    assert [t["id"] for t in json.loads(ready)] == ["TASK-005"]
    with pytest.raises(SystemExit):
        run("--awaiting", "nobody")
