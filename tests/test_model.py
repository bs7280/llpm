"""``model``: the exact model a ticket asks for, beside ``model_tier`` (TASK-032).

On both stores, with the ``board`` fixture of test_fields.py.
"""

from __future__ import annotations

import pytest

from llpm import mcp, parser, service
from llpm.__main__ import main
from llpm.store import MdTreeStore

from test_fields import Board, board, cli_json  # noqa: F401
from test_settings import VAULT, http_client, vault  # noqa: F401


def test_set_then_shown_everywhere(board, capsys):  # noqa: F811
    ticket_id = board.add()
    assert board.fm(ticket_id)["model"] is None  # from the bundled template
    main(["set", ticket_id, "model=opus-5.2"])
    assert board.fm(ticket_id)["model"] == "opus-5.2"

    for argv in (["list"], ["list", "--ready"], ["next"], ["board"]):
        assert cli_json(capsys, *argv)[0]["model"] == "opus-5.2", argv
        main(argv)
        assert "[opus-5.2, standard]" in capsys.readouterr().out, argv
    assert cli_json(capsys, "show", ticket_id)["model"] == "opus-5.2"
    main(["show", ticket_id])
    assert "Model:     opus-5.2\n" in capsys.readouterr().out


def test_unset_is_null_in_the_json_and_silent_in_the_text(board, capsys):  # noqa: F811
    ticket_id = board.add()
    board.write_key(ticket_id, model_tier=None)
    assert cli_json(capsys, "list")[0]["model"] is None
    main(["list"])
    assert "[" not in capsys.readouterr().out
    main(["show", ticket_id])
    assert "Model:" not in capsys.readouterr().out


def test_either_one_is_enough_to_dispatch_on(board):  # noqa: F811
    ticket_id = board.add()
    for model, tier, problems in (("opus-5.2", None, []), (None, "light", []),
                                  ("opus-5.2", "light", []), (None, None, ["no-tier"])):
        service.set_fields(board.store, ticket_id, {"model": model, "model_tier": tier})
        (ready,) = service.ready_tickets(board.store)
        assert ready["problems"] == problems
        assert [r["problems"] for r in service.lint_tickets(board.store)] == \
            ([problems] if problems else [])
        assert len(service.next_tickets(board.store)) == (0 if problems else 1)


@pytest.mark.parametrize("name", ["sonnet xy", "5", "2027-01-01", "true", "vendor/some-model:7b",
                                  "a=b", "# x: [y]"])
def test_any_string_is_kept_as_written(board, name):  # noqa: F811
    ticket_id = board.add()
    main(["set", ticket_id, f"model={name}"])
    assert service.get_ticket(board.store, ticket_id)["model"] == name


@pytest.mark.parametrize("value", [None, "null", "none", ""])
def test_null_clears_it(board, value):  # noqa: F811
    ticket_id = board.add()
    service.set_fields(board.store, ticket_id, {"model": "opus-5.2"})
    service.set_fields(board.store, ticket_id, {"model": value})
    assert service.get_ticket(board.store, ticket_id)["model"] is None


def test_the_tier_filter_looks_at_the_tier_alone(board):  # noqa: F811
    named, light = board.add("Named"), board.add("Light")
    service.set_fields(board.store, named, {"model": "opus-5.2", "model_tier": "heavy"})
    service.set_fields(board.store, light, {"model_tier": "light"})
    for tier, want in (("heavy", [named]), ("light", [light])):
        assert [t["id"] for t in service.next_tickets(board.store, tier=tier, limit=5)] == want


def test_carried_by_export(board, tmp_path):  # noqa: F811
    ticket_id = board.add()
    service.set_fields(board.store, ticket_id, {"model": "opus-5.2"})
    main(["export", ticket_id, "--to", str(tmp_path / "t.md")])
    assert parser.parse_text((tmp_path / "t.md").read_text())[0]["model"] == "opus-5.2"


def test_a_board_cannot_declare_it(board):  # noqa: F811
    board.declare({"model": "text"})
    with pytest.raises(service.Invalid, match="model: llpm uses that name itself"):
        service.load_board(board.store)


def test_patch_and_mcp(tmp_path, monkeypatch, vault):  # noqa: F811
    ticket_id = Board("mdtree", tmp_path, monkeypatch, vault).add()
    client, at = http_client(), f"/demo/tickets/{ticket_id}"
    assert client.patch(at, json={"model": "opus-5.2"}).json()["model"] == "opus-5.2"
    r = client.patch(at, json={"model": ["opus-5.2"]})
    assert r.status_code == 422 and "Invalid model" in r.json()["detail"]
    assert client.patch(at, json={"model": None}).json()["model"] is None

    session = mcp.Session(MdTreeStore(VAULT, "demo"))
    result = session.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "set_fields", "arguments": {"id": ticket_id, "fields": {"model": "sonnet xy"}}}})
    assert not result["result"].get("isError")
    assert client.get(at).json()["model"] == "sonnet xy"
