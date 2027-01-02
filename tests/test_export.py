"""One ticket out to a file and back (TASK-029), on both stores."""

import pytest

from llpm import parser
from llpm.__main__ import main

from test_body import ORIGINAL, Board

BODY = "## Description\n\nOld.\n\n---\n\n## Worklog\n"


def _ticket(ticket_id, ticket_type="task", parent=None, body=BODY):
    fm, _ = parser.parse_text(ORIGINAL)
    fm.update(id=ticket_id, type=ticket_type, parent=parent)
    return parser.serialize_document(fm, body)


class Project:
    """A Board holding a feature, its two tasks and one unrelated task."""

    DIRS = {"feature": "features", "task": "tasks"}

    def __init__(self, board, tmp_path):
        self.board = board
        self.out = tmp_path / "work"
        for ticket_id, kind, parent in (
            ("TASK-001", "task", "FEAT-001"),
            ("TASK-002", "task", "FEAT-001"),
            ("TASK-003", "task", None),
            ("FEAT-001", "feature", None),
        ):
            self.put(ticket_id, _ticket(ticket_id, kind, parent))

    def put(self, ticket_id, text):
        if self.board.kind == "dir":
            (self.board.path.parent / self._name(ticket_id)).write_text(text, newline="")
        else:
            self.board.notes[self._stem(ticket_id)] = text

    def text(self, ticket_id):
        if self.board.kind == "dir":
            return (self.board.path.parent / self._name(ticket_id)).read_text()
        return self.board.notes[self._stem(ticket_id)]

    def parsed(self, ticket_id):
        return parser.parse_text(self.text(ticket_id))

    def snapshot(self):
        return {i: self.text(i) for i in ("TASK-001", "TASK-002", "TASK-003", "FEAT-001")}

    def change_body(self, ticket_id, extra):
        fm, body = self.parsed(ticket_id)
        self.put(ticket_id, parser.serialize_document(fm, body + extra))

    def _name(self, ticket_id):
        # The fixture Board already wrote TASK-001 under this name.
        return "TASK-001_A_TICKET.md" if ticket_id == "TASK-001" else f"{ticket_id}_T.md"

    def _stem(self, ticket_id):
        kind = "feature" if ticket_id.startswith("FEAT") else "task"
        return f"repos.demo.llpm.{self.DIRS[kind]}.{ticket_id}"


@pytest.fixture(params=["dir", "mdtree"])
def project(request, tmp_path, monkeypatch):
    return Project(Board(request.param, tmp_path, monkeypatch), tmp_path)


def _append(path, text):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


def _fails(argv, capsys):
    with pytest.raises(SystemExit) as e:
        main([str(a) for a in argv])
    assert e.value.code == 1
    return capsys.readouterr().err


def _run(*argv):
    main([str(a) for a in argv])


class TestOneTicket:
    def test_the_file_is_the_ticket_plus_the_export_digest(self, project):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        fm, body = parser.parse_document(path)
        stored_fm, stored_body = project.parsed("TASK-001")
        assert fm.pop("export_base").startswith("sha256:")
        assert (fm, body) == (stored_fm, stored_body)

    def test_an_unedited_round_trip_changes_nothing(self, project, capsys):
        before = project.snapshot()
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        _run("import", "TASK-001", "--from", path)
        assert project.snapshot() == before
        assert "nothing to import" in capsys.readouterr().out

    def test_a_worklog_line_comes_back_and_no_field_does(self, project):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        before, _ = project.parsed("TASK-001")
        edited = path.read_text().replace("status: open", "status: closed")
        path.write_text(edited.replace("priority: high", "priority: low"))
        _append(path, "**2027-01-01 w1** -- found it\n")

        _run("import", "TASK-001", "--from", path)

        fm, body = project.parsed("TASK-001")
        assert body == BODY + "**2027-01-01 w1** -- found it\n"
        assert {**fm, "updated": None} == {**before, "updated": None}
        assert "export_base" not in fm

    def test_a_second_round_of_edits_imports_without_a_new_export(self, project):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        _append(path, "- one\n")
        _run("import", "TASK-001", "--from", path)
        _append(path, "- two\n")
        _run("import", "TASK-001", "--from", path)

        _fm, body = project.parsed("TASK-001")
        assert body == BODY + "- one\n- two\n"
        # ...and the store moving after that import is still caught.
        project.change_body("TASK-001", "planner's line\n")
        _append(path, "- three\n")
        with pytest.raises(SystemExit):
            _run("import", "TASK-001", "--from", path)

    def test_a_status_changed_meanwhile_survives(self, project):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        _run("status", "TASK-001", "in-progress")
        _append(path, "note\n")
        _run("import", "TASK-001", "--from", path)
        fm, body = project.parsed("TASK-001")
        assert fm["status"] == "in-progress"
        assert body == BODY + "note\n"

    @pytest.mark.parametrize("edited", [True, False])
    def test_a_body_changed_in_the_store_is_refused(self, project, capsys, edited):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        project.change_body("TASK-001", "planner's line\n")
        if edited:
            _append(path, "worker's line\n")
        before = project.snapshot()
        error = _fails(["import", "TASK-001", "--from", path], capsys)
        assert "TASK-001" in error and "--force" in error
        assert project.snapshot() == before

    def test_force_overwrites_with_an_edited_file(self, project):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        project.change_body("TASK-001", "planner's line\n")
        _append(path, "worker's line\n")
        _run("import", "TASK-001", "--from", path, "--force")
        assert project.parsed("TASK-001")[1] == BODY + "worker's line\n"

    def test_force_never_reverts_the_store_with_an_unedited_file(self, project):
        path = project.out / "ticket.md"
        _run("export", "TASK-001", "--to", path)
        project.change_body("TASK-001", "planner's line\n")
        before = project.snapshot()
        _run("import", "TASK-001", "--from", path, "--force")
        assert project.snapshot() == before

    def test_a_file_without_the_digest_needs_force(self, project, capsys):
        path = project.out / "ticket.md"
        project.out.mkdir()
        path.write_text(_ticket("TASK-001", body="by hand\n"))
        _fails(["import", "TASK-001", "--from", path], capsys)
        _run("import", "TASK-001", "--from", path, "--force")
        assert project.parsed("TASK-001")[1] == "by hand\n"

    @pytest.mark.parametrize("text", [
        _ticket("TASK-002", body="another ticket's\n"),
        "no frontmatter at all\n",
        _ticket("TASK-001", body="\n"),
    ])
    def test_a_wrong_or_broken_file_is_refused_even_with_force(self, project, capsys, text):
        path = project.out / "ticket.md"
        project.out.mkdir()
        path.write_text(text)
        before = project.snapshot()
        assert "TASK-001" in _fails(["import", "TASK-001", "--from", path, "--force"], capsys)
        assert project.snapshot() == before

    def test_crlf_in_a_stored_body_is_not_an_edit(self, project):
        project.put("TASK-002", _ticket("TASK-002", body="a\r\nb\r\n"))
        before = project.snapshot()
        path = project.out / "ticket.md"
        _run("export", "TASK-002", "--to", path)
        _run("import", "TASK-002", "--from", path)
        assert project.snapshot() == before


class TestFolder:
    def test_children_out_and_back(self, project, capsys):
        _run("export", "FEAT-001", "--children", "--to", project.out)
        assert sorted(p.name for p in project.out.iterdir()) == ["TASK-001.md", "TASK-002.md"]
        _append(project.out / "TASK-001.md", "one\n")
        _append(project.out / "TASK-002.md", "two\n")
        (project.out / "notes.md").write_text("scratch\n")
        # A worker's backup copy is not a second file for the ticket.
        copy = (project.out / "TASK-001.md").read_text().replace("one\n", "draft\n")
        (project.out / "TASK-001 copy.md").write_text(copy)

        _run("import", "--from", project.out)

        assert project.parsed("TASK-001")[1] == BODY + "one\n"
        assert project.parsed("TASK-002")[1] == BODY + "two\n"
        err = capsys.readouterr().err
        assert "Skipped notes.md" in err and "Skipped TASK-001 copy.md" in err

    def test_several_ids(self, project):
        _run("export", "TASK-001", "TASK-003", "--to", project.out)
        assert sorted(p.name for p in project.out.iterdir()) == ["TASK-001.md", "TASK-003.md"]

    def test_one_refusal_writes_none(self, project, capsys):
        _run("export", "FEAT-001", "--children", "--to", project.out)
        _append(project.out / "TASK-001.md", "one\n")
        _append(project.out / "TASK-002.md", "two\n")
        project.change_body("TASK-002", "planner's line\n")
        before = project.snapshot()
        error = _fails(["import", "--from", project.out], capsys)
        assert "TASK-002" in error and "TASK-001" not in error
        assert project.snapshot() == before

    def test_an_unknown_id_exports_nothing(self, project, capsys):
        _fails(["export", "TASK-001", "TASK-999", "--to", project.out], capsys)
        assert not project.out.exists()

    def test_the_mistakes(self, project, capsys):
        _fails(["export", "TASK-003", "--children", "--to", project.out], capsys)
        _run("export", "TASK-001", "--to", project.out / "one.md")
        _fails(["export", "TASK-001", "TASK-002", "--to", project.out / "one.md"], capsys)
        _fails(["import", "--from", project.out / "one.md"], capsys)
        _fails(["import", "TASK-001", "--from", project.out], capsys)
        _fails(["import", "TASK-001", "--from", project.out / "missing.md"], capsys)


class TestVaultCalls:
    @pytest.fixture
    def vault(self, tmp_path, monkeypatch):
        return Project(Board("mdtree", tmp_path, monkeypatch), tmp_path)

    @pytest.mark.parametrize("ticket_id", ["TASK-001", "FEAT-001"])
    def test_calls_for_one_round_trip(self, vault, ticket_id):
        path = vault.out / "ticket.md"
        stem = vault._stem(ticket_id)
        calls = vault.board.calls

        _run("export", ticket_id, "--to", path)
        _run("import", ticket_id, "--from", path)
        assert calls == [("GET", stem), ("GET", stem)]

        _append(path, "edit\n")
        calls.clear()
        _run("import", ticket_id, "--from", path)
        # The vault has no conditional write, so an edit costs a read first.
        assert calls == [("GET", stem), ("PUT", stem)]
