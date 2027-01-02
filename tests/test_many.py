"""``status``, ``set`` and ``archive`` over several tickets (TASK-030), on both
stores. The vault is a dict behind ``MdTreeStore._send``; nothing is sent."""

from __future__ import annotations

import fnmatch
import io
import json
import subprocess
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from llpm import commands, parser, service
from llpm.__main__ import main
from llpm.store import LocalDirStore, MdTreeStore, MdTreeStoreError

# Taken before conftest's autouse fixture stubs them.
HARVEST, HARVEST_MANY = commands._harvest_commits, commands._harvest_commits_many

NS = "repos.myrepo.llpm"
IDS = ["TASK-001", "TASK-002", "TASK-003"]


def note(ticket_id: str, status: str = "open") -> str:
    return (
        f"---\nid: {ticket_id}\ntype: task\ntitle: Ticket {ticket_id}\n"
        f"status: {status}\npriority: medium\neffort: small\nparent: null\n"
        f"blockers: []\ncreated: '2027-01-01'\nupdated: '2027-01-01'\n"
        f"completed: null\ntags: []\n---\n\nBody of {ticket_id}.\n"
    )


class Vault:
    def __init__(self, notes: dict[str, str], *, batch: bool = True, broken: str = ""):
        self.notes, self.batch, self.broken = notes, batch, broken
        self.calls: list[tuple[str, str]] = []  # (method, path)

    def send(self, req):
        url = req if isinstance(req, str) else req.full_url
        method = "GET" if isinstance(req, str) else req.get_method()
        split = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(split.query)
        path = split.path.removeprefix("/api/v1/")
        self.calls.append((method, path))

        def missing():
            raise urllib.error.HTTPError(url, 404, "no", None, None)

        def answer(data):
            return io.BytesIO(json.dumps(data).encode())

        if path == "notes:batch":
            if not self.batch:
                missing()
            results = []
            for item in json.loads(req.data)["notes"]:
                failed = bool(self.broken) and item["stem"].endswith(self.broken)
                if not failed:
                    self.notes[item["stem"]] = item["content"]
                results.append({"stem": item["stem"], "detail": "disk full",
                                "status": "error" if failed else "replaced"})
            return answer({"results": results})
        if path == "notes":
            stems = sorted(s for s in self.notes
                           if fnmatch.fnmatchcase(s, query["pattern"][0]))
            items = [{"stem": s} for s in stems]
            if "include" in query:
                for item in items:
                    item["frontmatter"] = parser.parse_text(self.notes[item["stem"]])[0]
            return answer({"items": items, "total": len(items)})

        stem, _, verb = path.removeprefix("notes/").partition("/")
        if method == "GET":
            if stem not in self.notes:
                missing()
            return io.BytesIO(self.notes[stem].encode())
        if method == "PUT":
            self.notes[stem] = json.loads(req.data)["content"]
        elif verb == "move":
            self.notes[query["new_stem"][0]] = self.notes.pop(stem)
        return answer({})

    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET"]


def vault_store(monkeypatch, ids=IDS, status="open", **kwargs):
    vault = Vault({f"{NS}.tasks.{i}": note(i, status) for i in ids}, **kwargs)
    monkeypatch.setattr(MdTreeStore, "_send", lambda self, req: vault.send(req))
    return MdTreeStore("http://vault.test", "myrepo"), vault


def dir_store(tmp_path, status="open"):
    tickets = tmp_path / "tickets"
    (tickets / "archive").mkdir(parents=True)
    for i in IDS:
        (tickets / f"{i}_T.md").write_text(note(i, status))
    return LocalDirStore(tmp_path)


@pytest.fixture(params=["dir", "mdtree"])
def board(request, tmp_path, monkeypatch):
    """``(store, snapshot)``; every ticket complete."""
    if request.param == "dir":
        store = dir_store(tmp_path, "complete")
        return store, lambda: {str(p): p.read_text() for p in tmp_path.rglob("*.md")}
    store, vault = vault_store(monkeypatch, status="complete")
    return store, lambda: dict(vault.notes)


class TestBothStores:
    def test_set_status_and_archive(self, board):
        store, _ = board
        service.set_fields_many(store, IDS, {"tags": "aged"})
        results = service.set_status_many(store, IDS, "closed")
        assert [r["id"] for r in results] == IDS
        assert [a["id"] for a in service.archive_many(store, IDS)] == IDS
        for ticket_id in IDS:
            ref, fm, body = store.read(ticket_id)
            assert "archive" in ref.parts
            assert (fm["status"], fm["tags"]) == ("closed", ["aged"])
            assert f"Body of {ticket_id}." in body

    @pytest.mark.parametrize("call, named", [
        (lambda s: service.set_fields_many(s, [*IDS, "TASK-999"], {"tags": "a"}), "TASK-999"),
        (lambda s: service.set_fields_many(s, IDS, {"priority": "urgent"}), "urgent"),
        (lambda s: service.set_fields_many(s, IDS, {"tags": "a", "parent": "FEAT-9"}), "FEAT-9"),
        (lambda s: service.set_status_many(s, [*IDS, "TASK-999"], "closed"), "TASK-999"),
        (lambda s: service.set_status_many(s, IDS, "done"), "done"),
        (lambda s: service.set_status_many(s, IDS, "closed", note="x"), "TASK-001"),
        (lambda s: service.archive_many(s, [*IDS, "TASK-999"]), "TASK-999"),
    ])
    def test_one_bad_entry_changes_nothing(self, board, call, named):
        store, snapshot = board
        before = snapshot()
        with pytest.raises(service.ServiceError, match=named):
            call(store)
        assert snapshot() == before

    def test_archive_refuses_an_unfinished_ticket(self, board):
        store, snapshot = board
        service.set_status(store, "TASK-003", "open")
        before = snapshot()
        with pytest.raises(service.Invalid, match="TASK-003 is 'open'"):
            service.archive_many(store, IDS)
        assert snapshot() == before

    def test_a_ticket_named_twice_is_changed_once(self, board):
        store, _ = board
        assert len(service.set_status_many(store, ["TASK-001", "task-001"], "closed")) == 1
        assert len(service.archive_many(store, ["TASK-001", "task-001"])) == 1


class TestVaultRequests:
    def test_a_hundred_tickets(self, monkeypatch):
        """One batch each for set and status and one move per ticket. How many
        commits and seconds that is belongs to the vault."""
        ids = [f"TASK-{n:03d}" for n in range(1, 101)]
        store, vault = vault_store(monkeypatch, ids=ids)
        service.set_fields_many(store, ids, {"tags": "aged"})
        service.set_status_many(store, ids, "complete")
        assert vault.writes() == [("POST", "notes:batch")] * 2
        assert len(vault.calls) == 202
        vault.calls.clear()
        service.archive_many(store, ids)
        assert len(vault.writes()) == 100
        assert len(vault.calls) == 101

    def test_no_batch_route_writes_one_by_one(self, monkeypatch):
        store, vault = vault_store(monkeypatch, batch=False)
        service.set_status_many(store, IDS, "closed")
        assert [m for m, _ in vault.writes()] == ["POST", "PUT", "PUT", "PUT"]
        assert [store.read(i)[1]["status"] for i in IDS] == ["closed"] * 3

    def test_a_note_the_vault_fails_is_named(self, monkeypatch):
        store, _ = vault_store(monkeypatch, broken="TASK-002")
        with pytest.raises(MdTreeStoreError, match="TASK-002.*disk full"):
            service.set_status_many(store, IDS, "closed")


class TestCli:
    @pytest.fixture
    def run(self, tmp_path, monkeypatch, capsys):
        dir_store(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(commands, "_today", lambda: "2027-01-02")

        def run(*argv):
            monkeypatch.setattr("sys.argv", ["llpm", "--docs-root", str(tmp_path), *argv])
            try:
                main()
                code = 0
            except SystemExit as e:
                code = e.code
            out = capsys.readouterr()
            return code, out.out, out.err

        return run

    def test_several_ids(self, run):
        assert run("set", *IDS, "priority=high")[1].splitlines() == [
            f"{i}: priority = high (was medium)" for i in IDS]
        assert run("status", *IDS, "complete")[1].splitlines() == [
            f"{i}: open -> complete" for i in IDS]
        assert run("archive", *IDS)[1].splitlines() == [
            f"Archived {i} -> tickets/archive/{i}_T.md" for i in IDS]

    def test_single_forms_are_unchanged(self, run):
        assert run("set", "TASK-001", "priority=high")[1] == (
            "TASK-001: priority = high (was medium)\n")
        assert run("status", "TASK-001", "--awaiting", "reviewer", "review")[1] == (
            "TASK-001: open -> review\n")
        assert run("status", "TASK-001", "closed")[1] == "TASK-001: review -> closed\n"
        assert run("archive", "TASK-001")[1] == (
            "Archived TASK-001 -> tickets/archive/TASK-001_T.md\n")
        code, _, err = run("set", "TASK-002", "priority", "high")
        assert code == 1 and "field=value" in err

    def test_unknown_id(self, run):
        code, out, err = run("status", "TASK-001", "TASK-999", "closed")
        assert (code, out) == (1, "")
        assert err == "Error: Ticket 'TASK-999' not found.\n"

    def test_commits_go_to_the_ticket_they_name(self, run, tmp_path, monkeypatch):
        monkeypatch.setattr(commands, "_harvest_commits_many", HARVEST_MANY)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        for subject in ("TASK-001: a", "TASK-002: b", "TASK-0020: c"):
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", subject], check=True)
        run("status", "TASK-001", "TASK-002", "review")
        store = LocalDirStore(tmp_path)
        for ticket_id in ("TASK-001", "TASK-002"):
            shas = store.read(ticket_id)[1]["commits"]
            assert shas == HARVEST(ticket_id) and len(shas) == 1
