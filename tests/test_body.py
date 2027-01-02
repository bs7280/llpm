"""Replacing a ticket's body (TASK-028), on both stores."""

import fnmatch
import io
import json
import urllib.error
import urllib.parse
from unittest.mock import patch

import pytest

from llpm import mcp, parser, service
from llpm.__main__ import main
from llpm.store import LocalDirStore, MdTreeStore

# A thematic break, fenced YAML with its own fences, trailing spaces and no
# final newline.
AWKWARD_BODY = (
    "\n## Description\n\n---\n\n```yaml\n---\nstatus: closed\n---\n```\n\n"
    "trailing spaces   \n\ttabbed, unicode ✓\n---\nlast line, no newline"
)

STEM = "repos.demo.llpm.tasks.TASK-001"

ORIGINAL = parser.serialize_document(
    {
        "id": "TASK-001", "type": "task", "title": "A ticket", "status": "open",
        "priority": "high", "effort": "small", "parent": None, "blockers": [],
        "created": "2026-01-01", "updated": "2026-01-01", "completed": None,
        "tags": ["a"], "managed_by": "llpm",
    },
    "## Description\n\nOld.\n",
)


class Board:
    """One ticket in a real store of either kind, in a checkout the CLI finds."""

    def __init__(self, kind, tmp_path, monkeypatch):
        self.kind = kind
        self.calls = []  # (method, stem) of each single-note request to the vault
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("LLPM_DOCS_ROOT", raising=False)
        config = tmp_path / ".llpm" / "config.toml"
        config.parent.mkdir()
        if kind == "dir":
            (tmp_path / "llpm" / "tickets").mkdir(parents=True)
            self.path = tmp_path / "llpm" / "tickets" / "TASK-001_A_TICKET.md"
            self.path.write_text(ORIGINAL, encoding="utf-8")
            config.write_text('[store]\nkind = "dir"\n')
            self.store = LocalDirStore(tmp_path / "llpm")
        else:
            self.notes = {STEM: ORIGINAL}
            config.write_text(
                '[store]\nkind = "mdtree"\nurl = "http://vault.test"\nstem = "demo"\n'
            )
            self.store = MdTreeStore("http://vault.test", "demo")
            monkeypatch.setattr(MdTreeStore, "_send", lambda _store, req: self._send(req))

    def _send(self, req):
        """The vault's note routes, as far as one ticket needs them: PUT stores
        the content verbatim and /raw gives it back."""
        url = req if isinstance(req, str) else req.full_url
        method = "GET" if isinstance(req, str) else req.get_method()
        parts = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote(parts.path)
        if path == "/api/v1/notes":  # a listing: `show` asks for children
            pattern = urllib.parse.parse_qs(parts.query)["pattern"][0]
            items = [
                {"stem": s, "frontmatter": parser.parse_text(text)[0]}
                for s, text in self.notes.items() if fnmatch.fnmatch(s, pattern)
            ]
            return io.BytesIO(json.dumps({"items": items, "total": len(items)}).encode())
        stem = path.removeprefix("/api/v1/notes/").removesuffix("/raw")
        self.calls.append((method, stem))
        if method == "PUT":
            self.notes[stem] = json.loads(req.data)["content"]
            return io.BytesIO(b"{}")
        if method == "GET" and stem in self.notes:
            return io.BytesIO(self.notes[stem].encode())
        raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO())

    def text(self):
        if self.kind == "dir":
            return self.path.read_text(encoding="utf-8")
        return self.notes[STEM]

    def parsed(self):
        return parser.parse_text(self.text())


@pytest.fixture(params=["dir", "mdtree"])
def board(request, tmp_path, monkeypatch):
    return Board(request.param, tmp_path, monkeypatch)


def _without_updated(fm):
    return {k: v for k, v in fm.items() if k != "updated"}


def _client(store):
    testclient = pytest.importorskip("fastapi.testclient")
    from llpm import api

    return testclient.TestClient(api.make_app(lambda repo: store))


class TestCli:
    def test_file_replaces_the_body_and_show_prints_it(self, board, tmp_path, capsys):
        before, _ = board.parsed()
        new = tmp_path / "spec.md"
        new.write_text(AWKWARD_BODY, encoding="utf-8")

        with patch("llpm.commands._today", return_value="2026-03-20"):
            main(["body", "task-001", "--file", str(new)])

        fm, body = board.parsed()
        assert body.encode() == new.read_bytes()
        assert fm["updated"] == "2026-03-20"
        assert _without_updated(fm) == _without_updated(before)
        assert "TASK-001: body replaced" in capsys.readouterr().out
        main(["show", "TASK-001"])
        assert AWKWARD_BODY in capsys.readouterr().out

    def test_stdin_replaces_the_body(self, board, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO(AWKWARD_BODY))
        monkeypatch.setattr("select.select", lambda r, w, x, t: (r, [], []))
        main(["body", "TASK-001"])
        assert board.parsed()[1] == AWKWARD_BODY

    def test_the_same_body_writes_nothing(self, board, tmp_path, capsys):
        before = board.text()
        same = tmp_path / "same.md"
        same.write_text(board.parsed()[1], encoding="utf-8")
        main(["body", "TASK-001", "--file", str(same)])
        assert board.text() == before
        assert "unchanged" in capsys.readouterr().out

    @pytest.mark.parametrize("content", ["", "  \n\n"])
    def test_an_empty_body_is_refused(self, board, tmp_path, capsys, content):
        before = board.text()
        empty = tmp_path / "empty.md"
        empty.write_text(content)
        with pytest.raises(SystemExit):
            main(["body", "TASK-001", "--file", str(empty)])
        assert board.text() == before
        assert "Error:" in capsys.readouterr().err

    @pytest.mark.parametrize("argv", [
        ["body", "TASK-001"],
        ["body", "TASK-001", "--file", "nope.md"],
        ["body", "TASK-999", "--file", "spec.md"],
    ])
    def test_no_input_missing_file_and_unknown_ticket(
        self, board, tmp_path, monkeypatch, capsys, argv
    ):
        before = board.text()
        (tmp_path / "spec.md").write_text("new")
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        with pytest.raises(SystemExit):
            main(argv)
        assert board.text() == before
        assert "Error:" in capsys.readouterr().err


class TestServiceCallers:
    def test_the_mcp_tool_replaces_the_body(self, board):
        reply = mcp.Session(board.store).handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "set_body",
                       "arguments": {"id": "TASK-001", "body": AWKWARD_BODY}},
        })
        assert reply["result"]["structuredContent"] == {"id": "TASK-001", "changed": True}
        assert board.parsed()[1] == AWKWARD_BODY

    def test_the_api_route_replaces_the_body(self, board):
        client = _client(board.store)
        reply = client.put("/demo/tickets/TASK-001/body", json={"body": AWKWARD_BODY})
        assert reply.status_code == 200
        assert reply.json()["body"] == AWKWARD_BODY
        assert board.parsed()[1] == AWKWARD_BODY
        missing = client.put("/demo/tickets/TASK-999/body", json={"body": "x"})
        assert missing.status_code == 404
        empty = client.put("/demo/tickets/TASK-001/body", json={"body": ""})
        assert empty.status_code == 422

    def test_all_three_go_through_one_function(self, board, tmp_path, monkeypatch):
        seen = []

        def fake(store, ticket_id, body, **kwargs):
            seen.append(body)
            return {"id": ticket_id, "changed": True, "ticket": {}}

        monkeypatch.setattr(service, "set_body", fake)
        (tmp_path / "cli.md").write_text("from cli")
        main(["body", "TASK-001", "--file", "cli.md"])
        mcp.TOOLS_BY_NAME["set_body"].run(
            mcp.Session(board.store), {"id": "TASK-001", "body": "from mcp"}
        )
        _client(board.store).put("/demo/tickets/TASK-001/body", json={"body": "from api"})
        assert seen == ["from cli", "from mcp", "from api"]
