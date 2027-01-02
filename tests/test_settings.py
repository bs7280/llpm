"""A board's settings live with the board (TASK-023).

The sources are the board's settings note (vault boards) and the project's
``.llpm/config.toml`` (the fallback, and a local-dir board's only source). What
is protected here: every surface follows the same ones, an edit is seen without
a restart, and the note is never mistaken for a ticket.

``MdTreeStore`` runs for real against a small in-memory vault served at its
``_send`` seam, because where the note lives is exactly what a fake would hide.
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
import urllib.request
from fnmatch import fnmatch

import pytest

from conftest import FakeStore
from llpm import commands, mcp, parser, service
from llpm.__main__ import main
from llpm.store import LocalDirStore, MdTreeStore

NOTE = "repos.demo.llpm.config"
VAULT = "https://vault.test"
APPROVE_TASKS = "---\nintake:\n  auto_approve: [task]\n---\n\n# Board settings\n"


class Vault:
    """The slice of the vault's HTTP API MdTreeStore uses, over a dict."""

    def __init__(self):
        self.notes: dict[str, str] = {}

    def send(self, _store, req):
        if not isinstance(req, urllib.request.Request):
            req = urllib.request.Request(req)
        url = urllib.parse.urlsplit(req.full_url)
        query = dict(urllib.parse.parse_qsl(url.query))
        path = url.path.removeprefix("/api/v1/notes").strip("/")
        if not path:
            stems = sorted(s for s in self.notes if fnmatch(s, query["pattern"]))
            items = [{"stem": s, "title": s} for s in stems]
            if query.get("include") == "frontmatter":
                for item in items:
                    item["frontmatter"] = parser.parse_text(self.notes[item["stem"]])[0]
            return self._answer({"items": items, "total": len(items)})
        stem, _, verb = urllib.parse.unquote(path).partition("/")
        if req.get_method() == "PUT":
            if query.get("if_absent") and stem in self.notes:
                raise self._error(req, 409)
            self.notes[stem] = json.loads(req.data)["content"]
            return self._answer({"stem": stem})
        if stem not in self.notes:
            raise self._error(req, 404)
        assert verb == "raw", f"unexpected request: {req.get_method()} {req.full_url}"
        return io.BytesIO(self.notes[stem].encode())

    @staticmethod
    def _answer(data):
        return io.BytesIO(json.dumps(data, default=str).encode())

    @staticmethod
    def _error(req, code):
        return urllib.error.HTTPError(req.full_url, code, "no", {}, io.BytesIO(b""))


@pytest.fixture
def vault(monkeypatch):
    v = Vault()
    monkeypatch.setattr(MdTreeStore, "_send", lambda self, req: v.send(self, req))
    return v


def write_config(tmp_path, monkeypatch, board: str = "", *, kind: str = "mdtree"):
    """A project checkout whose config file points at a board of this kind."""
    store = (f'[store]\nkind = "mdtree"\nurl = "{VAULT}"\nstem = "demo"\n' if kind == "mdtree"
             else '[store]\nkind = "dir"\nroot = "./llpm"\n')
    (tmp_path / ".llpm").mkdir(exist_ok=True)
    path = tmp_path / ".llpm" / "config.toml"
    path.write_text(f"{store}\n{board}")
    monkeypatch.chdir(tmp_path)
    if kind == "dir" and not (tmp_path / "llpm").exists():
        main(["init"])
    return path


def status_of(vault, ticket_id="TASK-001"):
    return parser.parse_text(vault.notes[f"repos.demo.llpm.tasks.{ticket_id}"])[0]["status"]


# -- one way to file a ticket per surface; each answers the status it landed in

def via_cli(vault):
    main(["create", "task", "Filed", "--origin", "agent", "--created-by", "a", "--body", "do it"])
    return status_of(vault)


def via_stdio_mcp(vault, monkeypatch):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "create_ticket",
        "arguments": {"type": "task", "title": "Filed", "body": "do it", "created_by": "a"}}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call) + "\n"))
    main(["mcp"])
    return status_of(vault)


def http_client():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from llpm import api
    store = MdTreeStore(VAULT, "demo")  # as `serve --vault` and marginalia build it
    return TestClient(api.make_app(lambda repo: store))


NEW = {"type": "task", "title": "Filed", "body": "do it", "created_by": "a"}


class TestEverySurfaceFollowsTheNote:
    def test_http(self, vault):
        vault.notes[NOTE] = APPROVE_TASKS
        r = http_client().post("/demo/tickets", json=NEW)
        assert (r.status_code, r.json()["status"]) == (201, "open")

    def test_http_mcp(self, vault):
        vault.notes[NOTE] = APPROVE_TASKS
        r = http_client().post("/demo/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "create_ticket", "arguments": NEW}})
        assert r.json()["result"]["structuredContent"]["status"] == "open"

    def test_cli(self, vault, tmp_path, monkeypatch):
        write_config(tmp_path, monkeypatch)
        vault.notes[NOTE] = APPROVE_TASKS
        assert via_cli(vault) == "open"

    def test_stdio_mcp(self, vault, tmp_path, monkeypatch):
        write_config(tmp_path, monkeypatch)
        vault.notes[NOTE] = APPROVE_TASKS
        assert via_stdio_mcp(vault, monkeypatch) == "open"

    def test_require_goal_too(self, vault, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch)
        vault.notes[NOTE] = "---\nintake:\n  require_goal: 'off'\n---\n"
        main(["orphans"])
        assert "off for this board" in capsys.readouterr().out

    def test_a_type_the_note_does_not_name_lands_draft(self, vault):
        vault.notes[NOTE] = APPROVE_TASKS
        r = http_client().post("/demo/tickets", json={**NEW, "type": "feature"})
        assert r.json()["status"] == "draft"


class TestNoNote:
    """As before the change: the local file decides, and with none, draft."""

    LOCAL = '[intake]\nauto_approve = ["task"]\n'

    def test_cli_follows_the_local_file(self, vault, tmp_path, monkeypatch):
        write_config(tmp_path, monkeypatch, self.LOCAL)
        assert via_cli(vault) == "open"

    def test_stdio_mcp_follows_the_local_file(self, vault, tmp_path, monkeypatch):
        write_config(tmp_path, monkeypatch, self.LOCAL)
        assert via_stdio_mcp(vault, monkeypatch) == "open"

    def test_nothing_set_anywhere_is_draft(self, vault, tmp_path, monkeypatch):
        write_config(tmp_path, monkeypatch)
        assert via_cli(vault) == "draft"

    def test_http_with_no_checkout_is_draft(self, vault):
        assert http_client().post("/demo/tickets", json=NEW).json()["status"] == "draft"


@pytest.fixture(params=["local", "vault"])
def store(request, tmp_path):
    """An empty board on each store, its local config file at tmp_path/c.toml."""
    if request.param == "local":
        (tmp_path / "docs" / "tickets").mkdir(parents=True)
        s = LocalDirStore(tmp_path / "docs")
    else:
        s = FakeStore()
    s.local_config = tmp_path / "c.toml"
    return s


class TestLocalFileOnBothStores:
    def test_no_file_is_the_defaults(self, store):
        assert service.board_settings(store, "intake") == service.BOARD_SETTINGS["intake"]

    def test_an_edit_is_seen_on_the_next_call(self, store):
        store.local_config.write_text('[intake]\nauto_approve = ["task"]\n')
        assert service.create_ticket(store, "task", "A", body="x")["status"] == "open"
        store.local_config.write_text("[intake]\nauto_approve = []\n")
        assert service.create_ticket(store, "task", "B", body="x")["status"] == "draft"

    def test_an_explicit_list_still_overrides(self, store):
        store.local_config.write_text('[intake]\nauto_approve = ["task"]\n')
        made = service.create_ticket(store, "task", "A", body="x", auto_approve=[])
        assert made["status"] == "draft"

    def test_a_section_that_is_not_a_table_is_named(self, store):
        store.local_config.write_text("intake = 3\n")
        with pytest.raises(service.Invalid, match="'intake' in .* must be a table"):
            service.board_settings(store, "intake")

    def test_a_broken_file_is_named(self, store):
        store.local_config.write_text("[intake\n")
        with pytest.raises(service.Invalid, match="Could not read .*c.toml"):
            service.board_settings(store, "intake")


class TestPrecedence:
    def test_the_note_wins_a_whole_section(self, tmp_path):
        store = FakeStore()
        store.local_config = tmp_path / "c.toml"
        store.local_config.write_text('[intake]\nauto_approve = ["task"]\nrequire_goal = "off"\n')
        store.blobs[store.settings_ref] = "---\nintake:\n  auto_approve: [feature]\n---\n"
        assert service.board_settings(store, "intake") == \
            {"auto_approve": ["feature"], "require_goal": "warn"}

    @pytest.mark.parametrize("front", ["title: Settings", "intake:"])
    def test_a_section_the_note_lacks_comes_from_the_file(self, tmp_path, front):
        store = FakeStore()
        store.local_config = tmp_path / "c.toml"
        store.local_config.write_text('[intake]\nrequire_goal = "off"\n')
        store.blobs[store.settings_ref] = f"---\n{front}\n---\n"
        assert service.board_settings(store, "intake")["require_goal"] == "off"

    def test_a_type_written_as_a_word_is_a_list_of_one(self):
        """A note is edited by hand: `auto_approve: research` must not be read
        as a substring test that also lets 'sea' through."""
        store = FakeStore()
        store.blobs[store.settings_ref] = "---\nintake:\n  auto_approve: task\n---\n"
        assert service.create_ticket(store, "task", "A", body="x")["status"] == "open"

    def test_a_broken_note_is_named_over_http(self, vault):
        vault.notes[NOTE] = "---\nintake: [unclosed\n---\n"
        r = http_client().post("/demo/tickets", json=NEW)
        assert r.status_code == 422
        assert NOTE in r.json()["detail"]
        assert not [s for s in vault.notes if ".tasks." in s]


class TestAServerSeesAChangedNote:
    def test_without_a_restart(self, vault):
        client = http_client()
        assert client.post("/demo/tickets", json=NEW).json()["status"] == "draft"
        vault.notes[NOTE] = APPROVE_TASKS
        assert client.post("/demo/tickets", json=NEW).json()["status"] == "open"
        vault.notes[NOTE] = "---\nintake:\n  auto_approve: []\n---\n"
        assert client.post("/demo/tickets", json=NEW).json()["status"] == "draft"


class TestTheNoteIsNotATicket:
    def test_never_listed_or_counted(self, vault, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch)
        # Worst case: a note whose frontmatter would pass for a ticket's.
        vault.notes[NOTE] = ("---\nid: TASK-900\ntype: task\ntitle: x\nstatus: open\n"
                             "priority: high\nintake:\n  auto_approve: [task]\n---\n")
        via_cli(vault)
        store = MdTreeStore(VAULT, "demo")
        assert [r.name for r in store.list_tickets()] == ["TASK-001"]
        assert [t["id"] for t in service.load_board(store, include_archive=True)] == ["TASK-001"]
        capsys.readouterr()
        main(["project", "--json"])
        assert json.loads(capsys.readouterr().out)["counts"]["total"] == 1


class TestConfigCommand:
    LOCAL = '[intake]\nauto_approve = ["task"]\n\n[tracker.status]\n'

    def test_prints_each_setting_and_its_source(self, vault, tmp_path, monkeypatch, capsys):
        path = write_config(tmp_path, monkeypatch, '[intake]\nauto_approve = ["task"]\n')
        main(["config"])
        out = capsys.readouterr().out
        assert f"{NOTE} (none yet)" in out and str(path) in out
        assert 'auto_approve = ["task"]  (from the local file)' in out
        assert 'require_goal = "warn"  (default)' in out

        vault.notes[NOTE] = "---\nintake:\n  auto_approve: [feature]\n  requir_goal: off\n---\n"
        main(["config"])
        out = capsys.readouterr().out
        assert 'auto_approve = ["feature"]  (from the note)' in out
        assert "the note wins" in out
        assert "requir_goal = false  (from the note; not a setting llpm knows, ignored)" in out

    def test_json(self, vault, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch)
        vault.notes[NOTE] = APPROVE_TASKS
        main(["config", "--json"])
        data = json.loads(capsys.readouterr().out)
        assert (data["note"], data["note_exists"]) == (NOTE, True)
        assert data["settings"][0] == {"section": "intake", "key": "auto_approve",
                                       "value": ["task"], "source": "note", "known": True}

    def test_a_dir_board_has_only_the_file(self, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch, '[intake]\nrequire_goal = "off"\n', kind="dir")
        capsys.readouterr()
        main(["config"])
        out = capsys.readouterr().out
        assert "Note:" not in out
        assert 'require_goal = "off"  (from the local file)' in out


class TestConfigPush:
    LOCAL = '[intake]\nauto_approve = ["task"]\nrequire_goal = "off"\n'

    def test_writes_the_board_sections_and_nothing_else(self, vault, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch, self.LOCAL)
        main(["config", "push"])
        assert f"Wrote [intake] to {NOTE}" in capsys.readouterr().out
        fm, _ = parser.parse_text(vault.notes[NOTE])
        assert fm == {"intake": {"auto_approve": ["task"], "require_goal": "off"}}
        # ...and it is in force for a server that has no checkout.
        assert http_client().post("/demo/tickets", json=NEW).json()["status"] == "open"

    def test_refuses_to_overwrite(self, vault, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch, self.LOCAL)
        vault.notes[NOTE] = "---\ntitle: mine\n---\n"
        with pytest.raises(SystemExit) as e:
            main(["config", "push"])
        assert e.value.code == 1
        assert "already has a settings note" in capsys.readouterr().err
        assert vault.notes[NOTE] == "---\ntitle: mine\n---\n"

    def test_nothing_to_push(self, vault, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch)
        with pytest.raises(SystemExit):
            main(["config", "push"])
        assert "no board settings to push" in capsys.readouterr().err
        assert vault.notes == {}

    def test_a_dir_board_has_no_note(self, tmp_path, monkeypatch, capsys):
        write_config(tmp_path, monkeypatch, self.LOCAL, kind="dir")
        with pytest.raises(SystemExit):
            main(["config", "push"])
        assert "This board is a local directory" in capsys.readouterr().err
