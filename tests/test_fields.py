"""Fields of a board's own, declared in its ``[fields]`` settings (TASK-026).

Run on a local-dir board and on a real ``MdTreeStore`` over the in-memory vault
of test_settings.py, with the declaration where each keeps it: the project's
config file, and the board's settings note.
"""

from __future__ import annotations

import json

import pytest

from llpm import mcp, parser, service
from llpm.__main__ import main
from llpm.store import LocalDirStore, MdTreeStore

from test_settings import NOTE, VAULT, http_client, vault, write_config  # noqa: F401

DECLARED = {"checks": "list", "load": ["light", "heavy"], "look": ["none", "agent"], "why": "text"}
AC = "## Acceptance Criteria\n\n- [ ] It works\n"


class Board:
    """One board and the checkout that points at it."""

    def __init__(self, kind, tmp_path, monkeypatch, vault):
        self.kind, self.vault = kind, vault
        self.path = write_config(tmp_path, monkeypatch, kind=kind)
        self.head = self.path.read_text()
        if kind == "dir":
            self.store = LocalDirStore(tmp_path / "llpm")
            self.store.local_config = self.path
        else:
            self.store = MdTreeStore(VAULT, "demo")
        self.declare(DECLARED)

    def declare(self, fields, **sections):
        sections = {"fields": fields, **sections}
        if self.kind == "dir":
            # A JSON string or array of strings is spelled the same in TOML.
            self.path.write_text(self.head + "".join(
                f"\n[{name}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in table.items())
                for name, table in sections.items()))
        else:
            self.vault.notes[NOTE] = parser.serialize_document(sections, "\n")

    def add(self, title="A ticket"):
        made = service.create_ticket(self.store, "task", title, body=AC, origin="human")
        service.set_fields(self.store, made["id"], {"effort": "small"})
        return made["id"]

    def fm(self, ticket_id):
        return self.store.read(ticket_id)[1]

    def write_key(self, ticket_id, **keys):
        """A key put on the ticket by something other than llpm."""
        ref, fm, body = self.store.read(ticket_id)
        self.store.write(ref, {**fm, **keys}, body)


@pytest.fixture(params=["dir", "mdtree"])
def board(request, tmp_path, monkeypatch, vault):  # noqa: F811
    return Board(request.param, tmp_path, monkeypatch, vault)


def cli_json(capsys, *argv):
    capsys.readouterr()
    main([*argv, "--json"])
    return json.loads(capsys.readouterr().out)


def refused(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        main(list(argv))
    assert e.value.code == 1
    return capsys.readouterr().err


class TestADeclaredField:
    def test_set_then_shown_everywhere(self, board, capsys):
        ticket_id = board.add()
        main(["set", ticket_id, "checks=turned, sim", "load=heavy", "why=two words"])
        want = {"checks": ["turned", "sim"], "load": "heavy", "look": None, "why": "two words"}
        for argv in (["list"], ["list", "--ready"], ["next"], ["board"]):
            (entry,) = cli_json(capsys, *argv)
            assert {k: entry[k] for k in want} == want, argv
        entry = cli_json(capsys, "show", ticket_id)
        assert {k: entry[k] for k in want} == want

        main(["show", ticket_id])
        out = capsys.readouterr().out
        assert "checks:    turned, sim\n" in out and "load:      heavy\n" in out
        assert "look:" not in out

    def test_in_the_backlog_json(self, board, capsys):
        ticket_id = board.add()
        main(["set", ticket_id, "load=light"])
        main(["status", ticket_id, "planned"])
        assert cli_json(capsys, "backlog")[0]["load"] == "light"

    def test_carried_by_export(self, board, tmp_path):
        ticket_id = board.add()
        main(["set", ticket_id, "checks=turned", "load=heavy"])
        main(["export", ticket_id, "--to", str(tmp_path / "t.md")])
        fm, _ = parser.parse_text((tmp_path / "t.md").read_text())
        assert (fm["checks"], fm["load"]) == (["turned"], "heavy")

    @pytest.mark.parametrize("field,value,says", [
        ("load", "medium", "Must be one of: light, heavy"),
        ("load", "", "Must be one of: light, heavy"),
        ("load", ["light"], "Must be one of"),
        ("checks", 3, "must be a list of strings"),
        ("checks", ["a", 1], "must be a list of strings"),
        ("why", 3, "must be text"),
        ("why", ["a"], "must be text"),
    ])
    def test_checked_against_its_kind(self, board, field, value, says):
        ticket_id = board.add()
        before = board.fm(ticket_id)
        with pytest.raises(service.Invalid, match=says):
            service.set_fields(board.store, ticket_id, {"priority": "high", field: value})
        assert board.fm(ticket_id) == before  # all or nothing

    def test_text_that_looks_like_something_else_stays_text(self, board):
        ticket_id = board.add()
        for value in ("9", "2027-01-01", "true"):
            service.set_fields(board.store, ticket_id, {"why": value})
            assert service.get_ticket(board.store, ticket_id)["why"] == value

    def test_null_clears(self, board):
        ticket_id = board.add()
        service.set_fields(board.store, ticket_id, {"checks": ["a"], "load": "heavy", "why": "x"})
        service.set_fields(board.store, ticket_id, {"checks": None, "load": "null", "why": None})
        got = service.get_ticket(board.store, ticket_id)
        assert (got["checks"], got["load"], got["why"]) == ([], None, None)

    def test_a_declared_word_beats_the_null_spelling(self, board):
        ticket_id = board.add()
        service.set_fields(board.store, ticket_id, {"look": "none"})
        assert service.get_ticket(board.store, ticket_id)["look"] == "none"

    def test_a_listing_can_be_trimmed_to_it(self, board):
        ticket_id = board.add()
        service.set_fields(board.store, ticket_id, {"load": "heavy"})
        for ready in (False, True):
            assert service.list_tickets(board.store, ready=ready, fields=["id", "load"]) == \
                [{"id": ticket_id, "load": "heavy"}]
        with pytest.raises(service.Invalid, match="Unknown field.*laod.*load"):
            service.list_tickets(board.store, fields=["laod"])


class TestAnUndeclaredField:
    def test_set_refuses_it_and_names_the_section(self, board, capsys):
        ticket_id = board.add()
        before = board.fm(ticket_id)
        err = refused(capsys, "set", ticket_id, "priority=high", "cheks=turned")
        assert "Unknown field 'cheks'" in err and "[fields]" in err and "checks" in err
        assert board.fm(ticket_id) == before

    def test_a_key_llpm_derives_is_not_settable(self, board):
        ticket_id = board.add()
        with pytest.raises(service.Invalid, match="Cannot set 'children'"):
            service.set_fields(board.store, ticket_id, {"children": "x"})

    def test_every_field_llpm_takes_is_still_taken(self, board):
        board.declare({})
        ticket_id, parent = board.add(), board.add()
        values = {"priority": "high", "effort": "large", "model_tier": "light",
                  "parent": parent, "tags": "a", "requires_human": "true", "hours": "3"}
        service.set_fields(board.store, ticket_id,
                           {f: values.get(f, "x") for f in service.SETTABLE_FIELDS})
        assert service.lint_tickets(board.store, ids=[ticket_id])[0]["problems"] == \
            ["requires-human"]

    def test_one_already_there_is_kept_and_reported(self, board, capsys):
        ticket_id, clean = board.add(), board.add("Clean")
        board.write_key(ticket_id, placement="mini")
        main(["set", ticket_id, "priority=high"])
        main(["status", ticket_id, "open"])
        assert board.fm(ticket_id)["placement"] == "mini"

        (entry,) = cli_json(capsys, "lint")
        assert (entry["id"], entry["problems"], entry["undeclared"]) == \
            (ticket_id, ["undeclared-field"], ["placement"])
        main(["lint"])
        assert "undeclared-field (placement)" in capsys.readouterr().out
        # The ready list carries lint's codes, and by default `next` still offers it.
        assert {t["id"]: t["problems"] for t in service.ready_tickets(board.store)} == \
            {ticket_id: ["undeclared-field"], clean: []}
        assert service.next_tickets(board.store)[0]["id"] == ticket_id
        assert "placement" not in service.get_ticket(board.store, ticket_id)

    def test_declaring_it_settles_it(self, board):
        ticket_id = board.add()
        board.write_key(ticket_id, placement="mini, laptop")
        board.declare({"placement": "list"})
        assert service.lint_tickets(board.store, ids=[ticket_id]) == []
        assert service.get_ticket(board.store, ticket_id)["placement"] == ["mini", "laptop"]


class TestTheDeclaration:
    @pytest.mark.parametrize("fields,says", [
        ({"checks": "number"}, "checks: a field is 'text', 'list' or a list"),
        ({"checks": []}, "checks: a field is 'text'"),
        ({"checks": [True, False]}, "quote words YAML reads"),
        ({"status": "text"}, "status: llpm uses that name itself"),
        ({"children": "text"}, "children: llpm uses that name itself"),
        ({"problems": "list"}, "problems: llpm uses that name itself"),
        ({"a b": "text"}, "a b: a field name is"),
    ])
    def test_a_bad_one_is_named(self, vault, fields, says):  # noqa: F811
        vault.notes[NOTE] = parser.serialize_document({"fields": fields}, "\n")
        with pytest.raises(service.Invalid, match=says):
            service.declared_fields(MdTreeStore(VAULT, "demo"))

    @pytest.mark.parametrize("argv", [["list"], ["list", "--ready"], ["board", "--json"],
                                      ["backlog", "--json"], ["next"], ["lint"],
                                      ["show", "TASK-001"], ["show", "TASK-001", "--json"]])
    def test_a_bad_one_is_an_error_line_not_a_traceback(self, board, capsys, argv):
        board.add()
        board.declare({"checks": "number"})
        assert "Error: [fields] checks:" in refused(capsys, *argv)

    def test_a_bad_one_does_not_stop_llpms_own_fields(self, board):
        ticket_id = board.add()
        board.declare({"checks": "number"})
        service.set_fields(board.store, ticket_id, {"priority": "high"})
        assert board.fm(ticket_id)["priority"] == "high"

    def test_config_lists_it_as_known(self, board, capsys):
        found = [s for s in cli_json(capsys, "config")["settings"] if s["section"] == "fields"]
        assert {s["key"]: s["value"] for s in found} == DECLARED
        assert all(s["known"] for s in found)

    def test_an_edit_is_seen_on_the_next_call(self, board):
        ticket_id = board.add()
        board.declare({})
        assert "load" not in service.get_ticket(board.store, ticket_id)
        board.declare(DECLARED)
        assert service.get_ticket(board.store, ticket_id)["load"] is None

    def test_read_once_per_listing(self, board, monkeypatch):
        """Not once per ticket: on the vault every read is a request."""
        for n in range(4):
            board.add(f"T{n}")
        calls = []
        real = service.declared_fields
        monkeypatch.setattr(service, "declared_fields", lambda s: calls.append(1) or real(s))
        for listing in (service.load_board, service.ready_tickets, service.next_tickets,
                        service.lint_tickets):
            calls.clear()
            listing(board.store)
            assert len(calls) == 1, listing.__name__


class TestPatchAndMcp:
    """Both go through ``service.set_fields``; the board is the vault one, as a
    server with no checkout sees it."""

    @pytest.fixture
    def ticket_id(self, tmp_path, monkeypatch, vault):  # noqa: F811
        return Board("mdtree", tmp_path, monkeypatch, vault).add()

    def test_patch(self, ticket_id):
        client = http_client()
        r = client.patch(f"/demo/tickets/{ticket_id}", json={"checks": ["turned"], "load": "heavy"})
        assert (r.status_code, r.json()["checks"], r.json()["load"]) == (200, ["turned"], "heavy")
        listed = client.get("/demo/tickets", params={"fields": "id,load"}).json()
        assert listed == [{"id": ticket_id, "load": "heavy"}]
        r = client.patch(f"/demo/tickets/{ticket_id}", json={"load": "medium"})
        assert r.status_code == 422 and "Must be one of: light, heavy" in r.json()["detail"]
        r = client.patch(f"/demo/tickets/{ticket_id}", json={"cheks": "x"})
        assert r.status_code == 422 and "[fields]" in r.json()["detail"]

    def test_a_bad_declaration_is_refused_before_a_write(self, ticket_id, vault):  # noqa: F811
        vault.notes[NOTE] = "---\nfields:\n  checks: number\n---\n"
        before = dict(vault.notes)
        client, at = http_client(), f"/demo/tickets/{ticket_id}"
        for r in (client.patch(at, json={"priority": "high"}),
                  client.post(f"{at}/status", json={"status": "review"}),
                  client.put(f"{at}/body", json={"body": "new"}),
                  client.post(f"{at}/waits", json={"stem": "repos.x.llpm.tasks.TASK-001"}),
                  client.post("/demo/tickets",
                              json={"type": "task", "title": "New", "created_by": "a"})):
            assert r.status_code == 422 and "[fields] checks:" in r.json()["detail"]
        assert vault.notes == before

    def test_mcp(self, ticket_id):
        session = mcp.Session(MdTreeStore(VAULT, "demo"))

        def call(name, **args):
            return session.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": args}})["result"]

        assert not call("set_fields", id=ticket_id, fields={"checks": ["turned"]}).get("isError")
        assert call("get_ticket", id=ticket_id)["structuredContent"]["checks"] == ["turned"]
        for fields, says in (({"load": "medium"}, "Must be one of"), ({"cheks": "x"}, "[fields]")):
            result = call("set_fields", id=ticket_id, fields=fields)
            assert result["isError"] and says in result["content"][0]["text"]
