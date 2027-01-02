"""Outside trackers as a write-through backend (FEAT-017).

The fake tracker in ``fixtures/fake_tracker.py`` is a real process with real
state, driven through ``kind = "command"``, so these tests cover the whole path
a board with a tracker takes: config -> store.tracker -> service -> tracker ->
mirror ticket. The Kaneo adapter is tested against a local HTTP server that
answers with the shapes Kaneo's own routes use.
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from llpm import commands, parser, service, tracker
from llpm.__main__ import main
from llpm.store import LocalDirStore
from llpm.tracker_kaneo import KaneoTracker, to_slug

FAKE = Path(__file__).parent / "fixtures" / "fake_tracker.py"
TODAY = "2026-12-14"

STATUS = {
    "Ideas": "draft",
    "To Do": "open",
    "In Progress": "in-progress",
    "In Review": "review",
    "To test": "review:human-verify",
    "Decide": "review:human-answer",
    "Done": "complete",
}


def command_config(**extra) -> dict:
    run = [sys.executable, str(FAKE)]
    return {
        "kind": "command",
        "id_prefix": "DS-",
        "alias_pattern": r"^(T\d+)\b",
        "commands": {
            "snapshot": [*run, "snapshot"],
            "create": [*run, "create", "{title}", "{description}", "{status}"],
            "set_status": [*run, "move", "{id}", "{status}"],
            "relate": [*run, "link", "{id}", "{kind}", "{other}"],
            "unrelate": [*run, "unlink", "{id}", "{kind}", "{other}"],
            "comment": [*run, "comment", "{id}", "{text}"],
        },
        "fields": {"id": "number", "status": "state", "description": "body",
                   "created_id": r"Created task (\d+)"},
        "status": dict(STATUS),
        "status_out": {"closed": "Done", "planned": "To Do"},
        **extra,
    }


def card(number, title, state, body="", blockers=(), parent=None) -> dict:
    return {"number": number, "title": title, "state": state, "body": body,
            "blockers": list(blockers), "parent": parent}


class Board:
    """A local-dir board with the fake tracker attached, and the tracker's state."""

    def __init__(self, tmp_path: Path, monkeypatch, tasks):
        self.state_path = tmp_path / "tracker.json"
        monkeypatch.setenv("FAKE_TRACKER_STATE", str(self.state_path))
        self.write_state({"next": max([t["number"] for t in tasks], default=0) + 1, "tasks": tasks})
        self.docs = tmp_path / "docs"
        (self.docs / "tickets").mkdir(parents=True)
        shutil.copytree(Path(__file__).parent / "fixtures" / "docs" / "templates",
                        self.docs / "templates")
        self.store = LocalDirStore(self.docs)
        self.store.tracker = tracker.build(command_config())

    def write_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state))

    @property
    def state(self) -> dict:
        return json.loads(self.state_path.read_text())

    def tracked(self, number) -> dict:
        return next(t for t in self.state["tasks"] if t["number"] == number)

    def edit_tracker(self, number, **changes) -> None:
        state = self.state
        next(t for t in state["tasks"] if t["number"] == number).update(changes)
        self.write_state(state)

    def fm(self, ticket_id) -> dict:
        return self.store.read(ticket_id)[1]

    def pull(self, **kw) -> dict:
        return service.pull(self.store, today=TODAY, **kw)

    def every_ticket_is_a_card(self) -> None:
        """[tracker] create = "tracker": FEAT-017's board, where `llpm create`
        makes a card. The default is "local" (FEAT-018)."""
        self.store.tracker = tracker.build(command_config(create="tracker"))


@pytest.fixture
def board(tmp_path, monkeypatch):
    b = Board(tmp_path, monkeypatch, [
        card(1, "T129 rules and screens", "In Progress", body="Move the rules out of the HUD."),
        card(2, "T130 start card", "To Do", blockers=[1]),
        card(3, "An idea with no number", "Ideas"),
        card(12, "T131 polish", "To test", parent=2),
    ])
    b.pull()
    return b


# -- vocabulary ---------------------------------------------------------------

class TestVocabulary:
    def test_tracker_status_to_llpm(self):
        t = tracker.Tracker({"status": STATUS})
        assert t.to_llpm_status("In Progress") == ("in-progress", None)
        assert t.to_llpm_status("To test") == ("review", "human-verify")
        assert t.to_llpm_status(" in progress ") == ("in-progress", None)  # case and spaces forgiven
        assert t.to_llpm_status("Blocked upstream") is None                 # never guessed
        assert t.to_llpm_status(None) is None

    def test_llpm_status_to_tracker(self):
        t = tracker.Tracker({"status": STATUS, "status_out": {"closed": "Done"}})
        assert t.to_tracker_status("review") == "In Review"
        assert t.to_tracker_status("review", "human-verify") == "To test"
        assert t.to_tracker_status("review", "push") == "In Review"   # no column for it: plain review
        assert t.to_tracker_status("closed") == "Done"                # explicit status_out
        with pytest.raises(tracker.TrackerError, match="no status for llpm's 'deferred'"):
            t.to_tracker_status("deferred")

    @pytest.mark.parametrize("table, message", [
        ({"Doing": "working"}, "not an llpm status"),
        ({"Doing": "open:human-verify"}, "awaiting value on 'review'"),
        ({"Doing": "review:whenever"}, "awaiting value on 'review'"),
    ])
    def test_a_wrong_table_is_refused_at_build(self, table, message):
        with pytest.raises(tracker.TrackerError, match=message):
            tracker.Tracker({"status": table})

    def test_aliases_come_from_the_title(self):
        t = tracker.Tracker({"alias_pattern": r"^(T\d+)\b"})
        assert t.aliases_for("t130 start card") == []          # the pattern is the board's to write
        assert t.aliases_for("T130 start card") == ["T130"]
        assert t.aliases_for("No number here") == []
        assert tracker.Tracker({}).aliases_for("T130 x") == []

    def test_build(self):
        assert tracker.build(None) is None
        assert isinstance(tracker.build(command_config()), tracker.CommandTracker)
        assert isinstance(tracker.build({"kind": "llpm.tracker:CommandTracker"}), tracker.CommandTracker)
        with pytest.raises(tracker.TrackerError, match="needs a 'kind'"):
            tracker.build({"url": "x"})
        with pytest.raises(tracker.TrackerError, match="unknown tracker kind 'jira'"):
            tracker.build({"kind": "jira"})
        with pytest.raises(tracker.TrackerError, match="cannot load tracker"):
            tracker.build({"kind": "nope.nothing:Missing"})


# -- pull ---------------------------------------------------------------------

class TestPull:
    def test_first_pull_is_the_backfill(self, tmp_path, monkeypatch):
        b = Board(tmp_path, monkeypatch, [
            card(1, "T129 rules and screens", "In Progress", body="Move the rules out of the HUD."),
            card(2, "T130 start card", "To Do", blockers=[1]),
            card(12, "T131 polish", "To test", parent=2),
        ])
        report = b.pull()
        assert report["created"] == ["DS-1", "DS-2", "DS-12"]
        assert report["updated"] == [] and report["unchanged"] == 0

        fm = b.fm("DS-2")
        assert fm["id"] == "DS-2" and fm["type"] == "task"
        assert fm["title"] == "T130 start card"
        assert fm["status"] == "open"
        assert fm["blockers"] == ["DS-1"]
        assert fm["aliases"] == ["T130"]
        assert (fm["tracker"], fm["tracker_id"], fm["tracker_status"]) == ("command", "DS-2", "To Do")
        assert fm["managed_by"] == "llpm"

        fm12 = b.fm("DS-12")
        assert (fm12["status"], fm12["awaiting"], fm12["parent"]) == ("review", "human-verify", "DS-2")
        _ref, _fm, body = b.store.read("DS-1")
        assert body == "Move the rules out of the HUD.\n\n## Worklog\n"

    def test_a_second_pull_writes_nothing(self, board):
        before = {p.name: p.stat().st_mtime_ns for p in (board.docs / "tickets").glob("*.md")}
        report = board.pull()
        assert (report["created"], report["updated"], report["unchanged"]) == ([], [], 4)
        assert before == {p.name: p.stat().st_mtime_ns for p in (board.docs / "tickets").glob("*.md")}

    def test_tracker_changes_arrive(self, board):
        board.edit_tracker(2, state="Decide", title="T130 the start card", blockers=[], parent=3)
        report = board.pull()
        assert report["updated"] == [
            {"id": "DS-2", "changes": ["title", "blockers", "parent", "status"]}]
        fm = board.fm("DS-2")
        assert fm["title"] == "T130 the start card"
        assert (fm["status"], fm["awaiting"]) == ("review", "human-answer")
        assert fm["tracker_status"] == "Decide"
        assert fm["blockers"] == [] and fm["parent"] == "DS-3"
        assert fm["updated"] == TODAY

    def test_what_llpm_owns_survives_a_pull(self, board):
        service.set_fields(board.store, "DS-2", {"effort": "small", "model_tier": "heavy"}, today=TODAY)
        ref, fm, _body = board.store.read("DS-2")
        board.store.write(ref, fm, "## Worklog\n- found the cause\n")
        board.edit_tracker(2, state="In Progress")
        board.pull()
        _ref, fm, body = board.store.read("DS-2")
        assert (fm["status"], fm["effort"], fm["model_tier"]) == ("in-progress", "small", "heavy")
        assert body == "## Worklog\n- found the cause\n"

    def test_status_follows_the_tracker_only_when_the_tracker_moved(self, board):
        # planned and open are both "To Do" on this board; the distinction is llpm's
        service.set_status(board.store, "DS-2", "planned", today=TODAY)
        assert board.tracked(2)["state"] == "To Do"
        assert board.pull()["unchanged"] == 4
        assert board.fm("DS-2")["status"] == "planned"
        board.edit_tracker(2, state="Done")
        board.pull()
        fm = board.fm("DS-2")
        assert (fm["status"], fm["completed"]) == ("complete", TODAY)

    def test_dry_run_reports_and_writes_nothing(self, board):
        board.edit_tracker(1, state="Done")
        state = board.state
        state["tasks"].append(card(20, "T140 new", "To Do"))
        board.write_state(state)
        report = board.pull(dry_run=True)
        assert report["created"] == ["DS-20"]
        assert report["updated"] == [{"id": "DS-1", "changes": ["status"]}]
        assert board.store.read("DS-20") is None
        assert board.fm("DS-1")["status"] == "in-progress"

    def test_a_task_gone_from_the_tracker_is_reported_not_deleted(self, board):
        state = board.state
        state["tasks"] = [t for t in state["tasks"] if t["number"] != 3]
        board.write_state(state)
        report = board.pull()
        assert report["missing"] == ["DS-3"]
        assert board.fm("DS-3")["title"] == "An idea with no number"

    def test_a_status_the_table_does_not_know_is_a_warning(self, board):
        board.edit_tracker(1, state="Parked")
        report = board.pull()
        assert report["warnings"] == [
            "DS-1: tracker status 'Parked' is not in [tracker.status]; its llpm status was left alone"]
        fm = board.fm("DS-1")
        assert (fm["status"], fm["tracker_status"]) == ("in-progress", "Parked")

    def test_a_board_without_a_tracker_has_nothing_to_pull(self, docs_root):
        with pytest.raises(service.Invalid, match=r"no \[tracker\]"):
            service.pull(LocalDirStore(docs_root))

    def test_a_tracker_that_cannot_answer_changes_nothing(self, board, monkeypatch):
        monkeypatch.setenv("FAKE_TRACKER_REFUSE", "snapshot")
        with pytest.raises(service.TrackerRefused, match="the board said no to snapshot"):
            board.pull()


# -- writes go to the tracker first ---------------------------------------------

class TestWriteThrough:
    def test_status_reaches_the_tracker_then_the_ticket(self, board):
        result = service.set_status(board.store, "DS-2", "in-progress", today=TODAY)
        assert (result["previous_status"], result["status"]) == ("open", "in-progress")
        assert board.tracked(2)["state"] == "In Progress"
        fm = board.fm("DS-2")
        assert (fm["status"], fm["tracker_status"]) == ("in-progress", "In Progress")

    def test_awaiting_picks_the_column(self, board):
        service.set_status(board.store, "DS-2", "review", awaiting="human-verify", today=TODAY)
        assert board.tracked(2)["state"] == "To test"
        service.set_status(board.store, "DS-2", "review", awaiting="push", today=TODAY)
        assert board.tracked(2)["state"] == "In Review"
        assert board.fm("DS-2")["awaiting"] == "push"

    def test_a_note_goes_with_the_move(self, board):
        service.set_status(board.store, "DS-2", "review", today=TODAY, note="42 passed in 3m")
        assert board.state["comments"] == [[2, "42 passed in 3m"]]

    def test_a_note_needs_a_tracked_ticket(self, docs_root):
        with pytest.raises(service.Invalid, match="--note is only valid"):
            service.set_status(LocalDirStore(docs_root), "TASK-001", "review", note="x")

    def test_a_refused_move_leaves_the_ticket_alone(self, board, monkeypatch):
        path = board.store.read("DS-2")[0]
        before = path.read_text()
        monkeypatch.setenv("FAKE_TRACKER_REFUSE", "move")
        with pytest.raises(service.TrackerRefused, match="the board said no to move.*nothing was changed"):
            service.set_status(board.store, "DS-2", "in-progress", today=TODAY)
        assert path.read_text() == before
        assert board.tracked(2)["state"] == "To Do"

    def test_a_status_the_board_has_no_column_for_is_refused(self, board):
        with pytest.raises(service.TrackerRefused, match="no status for llpm's 'deferred'"):
            service.set_status(board.store, "DS-2", "deferred", today=TODAY)
        assert board.fm("DS-2")["status"] == "open"

    def test_create_takes_the_trackers_id(self, board):
        board.every_ticket_is_a_card()
        result = service.create_ticket(board.store, "task", "T140 wind", body="Add wind.\n",
                                       origin="human", today=TODAY)
        assert result["id"] == "DS-13" and result["status"] == "open"
        made = board.tracked(13)
        assert (made["title"], made["state"], made["body"]) == ("T140 wind", "To Do", "Add wind.\n")
        fm = board.fm("DS-13")
        assert (fm["tracker"], fm["tracker_id"], fm["tracker_status"]) == ("command", "DS-13", "To Do")
        assert fm["aliases"] == ["T140"]
        assert board.pull()["unchanged"] == 5   # the mirror already agrees with the tracker

    def test_an_agents_create_lands_in_the_draft_column(self, board):
        board.every_ticket_is_a_card()
        result = service.create_ticket(board.store, "task", "maybe later", origin="agent", today=TODAY)
        assert result["status"] == "draft"
        assert board.tracked(13)["state"] == "Ideas"

    def test_a_refused_create_makes_no_ticket(self, board, monkeypatch):
        board.every_ticket_is_a_card()
        monkeypatch.setenv("FAKE_TRACKER_REFUSE", "create")
        with pytest.raises(service.TrackerRefused):
            service.create_ticket(board.store, "task", "T141 nope", origin="human", today=TODAY)
        assert len(list((board.docs / "tickets").glob("*.md"))) == 4

    def test_blockers_are_held_by_the_tracker(self, board):
        service.blocker_add(board.store, "DS-12", "DS-1", today=TODAY)
        assert board.tracked(12)["blockers"] == [1]
        assert board.fm("DS-12")["blockers"] == ["DS-1"]
        assert board.pull()["unchanged"] == 4
        service.blocker_rm(board.store, "DS-12", "DS-1", today=TODAY)
        assert board.tracked(12)["blockers"] == []
        assert board.fm("DS-12")["blockers"] == []

    def test_a_refused_relation_leaves_the_ticket_alone(self, board, monkeypatch):
        monkeypatch.setenv("FAKE_TRACKER_REFUSE", "link")
        with pytest.raises(service.TrackerRefused):
            service.blocker_add(board.store, "DS-12", "DS-1", today=TODAY)
        assert board.fm("DS-12")["blockers"] == []

    def test_a_blocker_must_be_in_the_tracker_too(self, board):
        service_only = parser.serialize_document({
            "id": "TASK-001", "type": "task", "title": "local only", "status": "open",
            "priority": "medium", "parent": None, "blockers": [], "created": TODAY,
            "updated": TODAY, "completed": None, "tags": [],
        }, "")
        (board.docs / "tickets" / "TASK-001_LOCAL_ONLY.md").write_text(service_only)
        with pytest.raises(service.Invalid, match="cannot hold a relation between them"):
            service.blocker_add(board.store, "DS-12", "TASK-001", today=TODAY)

    def test_title_and_parent_are_the_trackers(self, board):
        for field, value in (("title", "renamed here"), ("parent", "DS-1")):
            with pytest.raises(service.Invalid, match=f"Cannot set '{field}'.*tracker owns it"):
                service.set_fields(board.store, "DS-2", {field: value}, today=TODAY)
        for field in tracker.TRACKER_FIELDS:
            with pytest.raises(service.Invalid, match="managed automatically"):
                service.set_fields(board.store, "DS-2", {field: "x"}, today=TODAY)

    def test_comment(self, board):
        assert service.comment(board.store, "T130", "MERGE\nran the suite") == {
            "id": "DS-2", "tracker": "command"}
        assert board.state["comments"] == [[2, "MERGE\nran the suite"]]
        with pytest.raises(service.Invalid, match="Comment text is required"):
            service.comment(board.store, "DS-2", "  ")

    def test_comment_needs_a_tracked_ticket(self, docs_root):
        with pytest.raises(service.Invalid, match="not mirrored from an outside tracker"):
            service.comment(LocalDirStore(docs_root), "TASK-001", "hello")


# -- a process without the tracker must not change what the tracker owns --------

class TestGuard:
    @pytest.fixture
    def bare(self, board):
        """The same board, opened by something that has no [tracker] config:
        `llpm serve --vault`, marginalia's mount."""
        return LocalDirStore(board.docs)

    def test_status_is_refused(self, bare):
        with pytest.raises(service.Invalid, match="mirrored from the 'command' tracker, which owns its status"):
            service.set_status(bare, "DS-2", "in-progress", today=TODAY)
        assert bare.read("DS-2")[1]["status"] == "open"

    def test_blockers_are_refused(self, bare):
        with pytest.raises(service.Invalid, match="which owns its blockers"):
            service.blocker_add(bare, "DS-12", "DS-1", today=TODAY)
        with pytest.raises(service.Invalid, match="which owns its blockers"):
            service.blocker_rm(bare, "DS-2", "DS-1", today=TODAY)

    def test_what_llpm_owns_is_still_writable(self, bare):
        service.set_fields(bare, "DS-2", {"effort": "small"}, today=TODAY)
        assert bare.read("DS-2")[1]["effort"] == "small"

    def test_a_tracker_of_another_kind_does_not_count(self, bare):
        bare.tracker = tracker.Tracker({"status": STATUS})   # kind "base", not "command"
        with pytest.raises(service.Invalid, match="no \\[tracker\\] of that kind"):
            service.set_status(bare, "DS-2", "in-progress", today=TODAY)


# -- the board is people's, the work is llpm's (FEAT-018) -----------------------

READY = "## Acceptance Criteria\n- towns load in under two seconds\n"


class TestLocalTickets:
    """`[tracker] create = "local"`, the default: the tracker's cards are what
    people wrote, and `llpm create` makes llpm's own tickets beside them."""

    def task(self, board, title, **kw) -> str:
        kw.setdefault("origin", "human")
        return service.create_ticket(board.store, "task", title, today=TODAY, **kw)["id"]

    def test_create_is_local_and_the_tracker_never_hears_of_it(self, board):
        before = board.state
        new_id = self.task(board, "Profile the town load", parent="DS-3", body=READY)
        assert new_id == "TASK-001"
        assert board.state == before
        fm = board.fm("TASK-001")
        assert fm["parent"] == "DS-3" and fm["status"] == "open"
        assert not set(tracker.TRACKER_FIELDS) & set(fm)
        assert service.get_ticket(board.store, "DS-3")["children"] == ["TASK-001"]

    def test_a_card_is_named_by_its_alias(self, board):
        assert board.fm(self.task(board, "Fix it", parent="t130"))["parent"] == "DS-2"

    def test_a_local_ticket_answers_to_the_number_in_its_title(self, board):
        new_id = self.task(board, "T301 wind", parent="DS-3")
        assert board.fm(new_id)["aliases"] == ["T301"]
        got = service.get_ticket(board.store, "t301")
        assert (got["id"], got["aliases"], got["tracker"]) == (new_id, ["T301"], None)
        assert "aliases" not in board.fm(self.task(board, "no number here"))

        # the handle follows the title, and is dropped with it
        service.set_fields(board.store, "T301", {"title": "T302 wind"}, today=TODAY)
        assert board.fm(new_id)["aliases"] == ["T302"]
        service.set_fields(board.store, "T302", {"title": "T302 more wind"}, today=TODAY)
        assert board.fm(new_id)["aliases"] == ["T302"]
        service.set_fields(board.store, new_id, {"title": "wind"}, today=TODAY)
        assert "aliases" not in board.fm(new_id)

    def test_a_number_that_is_taken_is_refused(self, board):
        with pytest.raises(service.Conflict, match="'T130' already names ticket DS-2"):
            self.task(board, "T130 again")
        new_id = self.task(board, "T301 wind")
        with pytest.raises(service.Conflict, match="'T130' already names ticket DS-2"):
            service.set_fields(board.store, new_id, {"title": "T130 wind"}, today=TODAY)
        assert board.fm(new_id)["title"] == "T301 wind"
        assert len(list((board.docs / "tickets").glob("TASK-*.md"))) == 1

    def test_a_detached_ticket_keeps_its_number_in_listings(self, board):
        service.detach(board.store, ["T130"], today=TODAY)
        row = next(t for t in service.list_tickets(board.store) if t["id"] == "DS-2")
        assert (row["aliases"], row["tracker"]) == (["T130"], None)

    def test_a_ticket_needs_no_card(self, board):
        new_id = self.task(board, "Cheaper harness runs")
        assert board.fm(new_id)["parent"] is None

    def test_a_local_tickets_status_is_llpms(self, board):
        new_id = self.task(board, "Profile the town load", parent="DS-1", body=READY)
        before = board.state
        service.set_status(board.store, new_id, "in-progress", today=TODAY)
        assert board.fm(new_id)["status"] == "in-progress"
        assert board.state == before
        report = board.pull()
        assert (report["created"], report["updated"], report["unchanged"]) == ([], [], 4)
        assert board.fm(new_id)["status"] == "in-progress"

    def test_the_create_mode_must_be_one_llpm_knows(self):
        with pytest.raises(tracker.TrackerError, match="create = 'cards': must be one of local, tracker"):
            tracker.build(command_config(create="cards"))

    def test_detach_makes_a_mirrored_ticket_llpms_own(self, board):
        assert service.detach(board.store, ["T130", "DS-12", "ds-2"], today=TODAY) == {
            "detached": ["DS-2", "DS-12"]}
        fm = board.fm("DS-2")
        assert not {"tracker", "tracker_id", "tracker_status", "tracker_url"} & set(fm)
        assert (fm["aliases"], fm["status"], fm["blockers"]) == (["T130"], "open", ["DS-1"])

        # llpm owns the status now: the card does not move
        service.set_status(board.store, "T130", "deferred", today=TODAY)
        assert board.tracked(2)["state"] == "To Do"

        # and a pull never takes it back, whatever happens to the card
        board.edit_tracker(2, state="Done", title="T130 renamed on the board")
        report = board.pull()
        assert sorted(report["detached"]) == ["DS-12", "DS-2"]
        assert (report["updated"], report["missing"], report["unchanged"]) == ([], [], 2)
        fm = board.fm("DS-2")
        assert (fm["title"], fm["status"]) == ("T130 start card", "deferred")

    def test_a_detached_ticket_whose_card_is_removed_is_not_missing(self, board):
        service.detach(board.store, ["DS-3"], today=TODAY)
        state = board.state
        state["tasks"] = [t for t in state["tasks"] if t["number"] != 3]
        board.write_state(state)
        report = board.pull()
        assert (report["missing"], report["detached"]) == ([], [])
        assert board.fm("DS-3")["title"] == "An idea with no number"

    def test_detach_checks_every_id_before_it_writes(self, board):
        local = self.task(board, "Already llpm's")
        with pytest.raises(service.Invalid, match=f"{local} is not mirrored.*already llpm's own"):
            service.detach(board.store, ["DS-2", local], today=TODAY)
        assert board.fm("DS-2")["tracker"] == "command"
        with pytest.raises(service.NotFound):
            service.detach(board.store, ["DS-2", "DS-999"], today=TODAY)
        assert board.fm("DS-2")["tracker"] == "command"

    def ready_card_and_ticket(self, board) -> str:
        """DS-2 as an open card that lacks nothing a worker would need, and a
        local ticket just as ready."""
        board.edit_tracker(2, blockers=[])
        board.pull()
        ref, fm, _body = board.store.read("DS-2")
        board.store.write(ref, fm, READY)
        local = self.task(board, "Profile the town load", parent="DS-2", body=READY)
        for ticket_id in ("DS-2", local):
            service.set_fields(board.store, ticket_id,
                               {"effort": "small", "model_tier": "light"}, today=TODAY)
        return local

    def test_next_hands_out_the_work_never_the_card(self, board):
        local = self.ready_card_and_ticket(board)
        assert [t["id"] for t in service.next_tickets(board.store, limit=5)] == [local]
        # Where cards are work too, the card is listed as ready but waits for
        # the ticket below it (open-children, TASK-027).
        board.every_ticket_is_a_card()
        assert [t["id"] for t in service.next_tickets(board.store, limit=5)] == [local]
        assert {t["id"]: t["problems"] for t in service.ready_tickets(board.store)} == {
            "DS-2": ["open-children"], local: []}

    def test_lint_names_a_card_only_when_asked(self, board):
        self.ready_card_and_ticket(board)
        service.set_fields(board.store, "DS-2", {"effort": None}, today=TODAY)
        assert service.lint_tickets(board.store) == []
        assert service.lint_tickets(board.store, ids=["T130"])[0]["problems"] == ["card"]
        board.every_ticket_is_a_card()
        assert service.lint_tickets(board.store)[0]["problems"] == ["open-children", "no-effort"]

    def test_cards_says_what_each_card_is_owed(self, board):
        feature = service.create_ticket(board.store, "feature", "Towns load faster",
                                        parent="DS-1", origin="human", today=TODAY)["id"]
        tasks = [self.task(board, title, parent=feature, body=READY)
                 for title in ("Profile it", "Fix what it finds")]
        self.task(board, "Cheaper harness runs", body=READY)   # serves no card

        def cards(**kw):
            return {c["id"]: c for c in service.cards(board.store, **kw)}

        report = cards()
        assert sorted(report) == ["DS-1", "DS-12", "DS-2", "DS-3"]
        assert report["DS-1"]["state"] == "in-flight" and report["DS-1"]["done"] == 0
        assert [w["id"] for w in report["DS-1"]["work"]] == [feature, *tasks]
        # DS-12 is DS-2's subtask in the tracker: a card of its own, not DS-2's work
        assert (report["DS-2"]["state"], report["DS-2"]["work"]) == ("unplanned", [])

        for ticket_id in (*tasks, feature):
            service.set_status(board.store, ticket_id, "complete", today=TODAY)
        assert cards()["DS-1"]["state"] == "hand-back"

        # handing back is one explicit move, with a line for the card's people
        service.set_status(board.store, "DS-1", "review", awaiting="human-verify", today=TODAY,
                           note="Towns load in half the time. Try a Huge one.")
        assert board.tracked(1)["state"] == "To test"
        assert board.state["comments"] == [[1, "Towns load in half the time. Try a Huge one."]]
        assert cards()["DS-1"]["state"] == "handed-back"

        board.edit_tracker(1, state="Done")
        board.pull()
        assert "DS-1" not in cards()
        assert cards(include_done=True)["DS-1"]["done"] == 3


# -- ids and aliases ------------------------------------------------------------

class TestIds:
    def test_an_alias_reads_the_ticket(self, board):
        assert service.get_ticket(board.store, "T130")["id"] == "DS-2"
        assert service.get_ticket(board.store, "t130")["id"] == "DS-2"
        with pytest.raises(service.NotFound):
            service.get_ticket(board.store, "T999")

    def test_an_alias_changes_the_ticket(self, board):
        service.set_status(board.store, "T130", "in-progress", today=TODAY)
        assert board.tracked(2)["state"] == "In Progress"
        service.blocker_add(board.store, "T131", "T129", today=TODAY)
        assert board.fm("DS-12")["blockers"] == ["DS-1"]

    def test_an_alias_on_two_tickets_is_refused(self, board):
        board.edit_tracker(3, title="T130 a second card with the same number")
        board.pull()
        with pytest.raises(service.Invalid, match="alias of more than one ticket: DS-2, DS-3"):
            service.get_ticket(board.store, "T130")

    def test_an_id_is_not_a_prefix_of_a_longer_one(self, board):
        # DS-1 and DS-12 both exist; unpadded ids must not find each other
        assert board.fm("DS-1")["title"] == "T129 rules and screens"
        assert board.fm("DS-12")["title"] == "T131 polish"
        state = board.state
        state["tasks"] = [t for t in state["tasks"] if t["number"] != 1]
        board.write_state(state)
        board.store.read("DS-1")[0].unlink()
        assert board.store.read("DS-1") is None

    def test_the_json_shape_says_where_the_ticket_lives(self, board):
        assert service.get_ticket(board.store, "DS-2")["tracker"] == {
            "kind": "command", "id": "DS-2", "status": "To Do", "url": None, "aliases": ["T130"]}

    def test_a_plain_ticket_has_no_tracker(self, docs_root):
        assert service.get_ticket(LocalDirStore(docs_root), "TASK-001")["tracker"] is None


# -- the CLI: config in the checkout is what turns it on ------------------------

def _toml(value) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(value)


class TestCli:
    @pytest.fixture
    def project(self, tmp_path, monkeypatch):
        b = Board(tmp_path, monkeypatch, [
            card(1, "T129 rules and screens", "In Progress"),
            card(2, "T130 start card", "To Do", blockers=[1]),
        ])
        cfg = command_config()
        lines = ["[store]", 'kind = "dir"', 'root = "./docs"', "", "[tracker]"]
        lines += [f"{k} = {_toml(v)}" for k, v in cfg.items() if not isinstance(v, dict)]
        for table in ("commands", "fields", "status", "status_out"):
            lines += ["", f"[tracker.{table}]"]
            lines += [f"{_toml(k)} = {_toml(v)}" for k, v in cfg[table].items()]
        (tmp_path / ".llpm").mkdir()
        (tmp_path / ".llpm" / "config.toml").write_text("\n".join(lines) + "\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(commands, "_today", lambda: TODAY)
        return b

    def test_pull(self, project, capsys):
        main(["pull", "--dry-run"])
        assert "DS-1: would be created" in capsys.readouterr().out
        main(["pull"])
        out = capsys.readouterr().out
        assert "DS-1: created" in out and "DS-2: created" in out
        assert "command: 2 tasks -- 2 created, 0 updated, 0 unchanged" in out
        main(["pull", "--json"])
        assert json.loads(capsys.readouterr().out)["unchanged"] == 2

    def test_status_with_a_note_by_alias(self, project, capsys):
        main(["pull"])
        main(["status", "T130", "review", "--note", "ok"])
        assert "DS-2: open -> review" in capsys.readouterr().out
        assert project.tracked(2)["state"] == "In Review"
        assert project.state["comments"] == [[2, "ok"]]

    def test_comment_and_show(self, project, capsys):
        main(["pull"])
        main(["comment", "T129", "second look: MERGE"])
        assert "DS-1: comment left on its command card" in capsys.readouterr().out
        main(["show", "T129"])
        out = capsys.readouterr().out
        assert "T129 rules and screens" in out
        assert "Tracker:   command DS-1 (In Progress)" in out
        assert "Aliases:   T129" in out

    def test_a_blocker_named_by_alias_reads_back_as_its_ticket(self, project, capsys):
        main(["pull"])
        main(["blocker", "rm", "T130", "--blocked-by", "t129"])
        assert "DS-2: removed blocker 'DS-1'" in capsys.readouterr().out
        main(["blocker", "add", "T130", "--blocked-by", "T129"])
        assert "DS-2: now blocked by 'DS-1'" in capsys.readouterr().out
        assert project.tracked(2)["blockers"] == [1]

    def test_create_cards_and_detach(self, project, capsys):
        main(["pull"])
        capsys.readouterr()
        main(["create", "task", "Profile it", "--parent", "T130", "--origin", "human"])
        assert "Created TASK-001: Profile it" in capsys.readouterr().out
        assert [t["number"] for t in project.state["tasks"]] == [1, 2]

        main(["cards"])
        out = capsys.readouterr().out
        assert "DS-2     [To Do] T130 start card -- 0/1 done (TASK-001 draft)" in out
        assert "DS-1     [In Progress] T129 rules and screens -- no work planned" in out
        assert "2 cards: 1 in flight, 1 no work planned" in out

        main(["status", "TASK-001", "complete"])
        capsys.readouterr()
        main(["cards"])
        assert "-- HAND BACK: 1/1 done, and the card has not moved" in capsys.readouterr().out

        main(["detach", "T129"])
        assert "DS-1: detached; llpm owns it now, and its card was not touched" in capsys.readouterr().out
        main(["pull"])
        out = capsys.readouterr().out
        assert "DS-1: detached, llpm's own ticket; its card is still in the tracker" in out
        assert "command: 2 tasks -- 0 created, 0 updated, 1 unchanged, 1 detached" in out
        main(["cards", "--json"])
        assert [c["id"] for c in json.loads(capsys.readouterr().out)] == ["DS-2"]

    def test_a_refusal_is_one_error_line(self, project, capsys, monkeypatch):
        main(["pull"])
        monkeypatch.setenv("FAKE_TRACKER_REFUSE", "move")
        with pytest.raises(SystemExit) as exit_info:
            main(["status", "DS-2", "in-progress"])
        assert exit_info.value.code == 1
        assert "Error: tracker refused 'set_status' (exit 3): the board said no to move" in capsys.readouterr().err

    def test_a_broken_tracker_table_stops_every_command(self, project, capsys):
        cfg = Path(".llpm/config.toml")
        cfg.write_text(cfg.read_text().replace('kind = "command"', 'kind = "jira"'))
        with pytest.raises(SystemExit):
            main(["list"])
        assert "unknown tracker kind 'jira'" in capsys.readouterr().err


# -- kind = "command" details ---------------------------------------------------

class TestCommandKind:
    def test_a_verb_with_no_command_is_refused_when_needed(self, tmp_path, monkeypatch):
        b = Board(tmp_path, monkeypatch, [card(1, "T1 a", "To Do")])
        cfg = command_config()
        del cfg["commands"]["comment"]
        b.store.tracker = tracker.build(cfg)
        b.pull()
        with pytest.raises(service.TrackerRefused, match=r"\[tracker.commands\] has no 'comment' command"):
            service.comment(b.store, "DS-1", "hello")

    def test_a_missing_program_is_a_refusal(self):
        t = tracker.build({"kind": "command", "commands": {"snapshot": ["/no/such/program"]}})
        with pytest.raises(tracker.TrackerError, match="tracker command not found"):
            t.snapshot()

    def test_placeholders(self):
        assert tracker._fill("--title={title}", {"title": "a {b} c"}) == "--title=a {b} c"
        assert tracker._fill("{note}", {"note": None}) == ""
        assert tracker._fill("{unknown} stays", {}) == "{unknown} stays"

    def test_dates(self):
        assert tracker._day("2026-12-14T19:25:33.000Z") == "2026-12-14"
        assert tracker._day(1797275133000) == "2026-12-14"
        assert tracker._day("") is None and tracker._day("soon") is None


# -- kind = "kaneo", against a server that answers like Kaneo -------------------

class FakeKaneo:
    """Just enough of Kaneo's REST API (routes and shapes from its source at
    12396e36) to drive the adapter: one workspace, one project "DS"."""

    def __init__(self):
        self.tasks = {
            "t-a": {"id": "t-a", "number": 1, "title": "T129 rules", "status": "in-progress",
                    "description": "Move the rules.", "priority": "urgent",
                    "createdAt": "2026-12-10T15:00:00.000Z"},
            "t-b": {"id": "t-b", "number": 2, "title": "T130 start card", "status": "to-do",
                    "description": None, "priority": "no-priority",
                    "createdAt": "2026-12-11T15:00:00.000Z"},
            "t-c": {"id": "t-c", "number": 3, "title": "old", "status": "archived",
                    "description": None, "priority": "low", "createdAt": "2026-12-01T00:00:00.000Z"},
        }
        self.relations = [{"id": "r-1", "sourceTaskId": "t-a", "targetTaskId": "t-b",
                           "relationType": "blocks"}]
        self.comments = []
        self.requests = []
        self.page_size = 2   # force paging

    def handle(self, method, path, query, body, headers):
        self.requests.append((method, path))
        if headers.get("Authorization") != "Bearer k-secret":
            return 401, {"error": "unauthorized"}
        if (method, path) == ("GET", "/api/workspace"):
            return 200, [{"id": "ws-1", "slug": "team", "name": "Team"}]
        if (method, path) == ("GET", "/api/project"):
            assert query["workspaceId"] == ["ws-1"]
            return 200, [{"id": "p-1", "workspaceId": "ws-1", "slug": "DS", "name": "Drone Strike"},
                         {"id": "p-2", "workspaceId": "ws-1", "slug": "OTHER", "name": "Other"}]
        if (method, path) == ("GET", "/api/task/tasks/p-1"):
            page = int(query.get("page", ["1"])[0])
            rows = sorted(self.tasks.values(), key=lambda t: t["number"])
            chunk = rows[(page - 1) * self.page_size: page * self.page_size]
            columns = [{"id": slug, "slug": slug, "name": slug.title(), "isFinal": slug == "done",
                        "tasks": [t for t in chunk if t["status"] == slug]}
                       for slug in ("to-do", "in-progress", "in-review", "done")]
            return 200, {
                "data": {"id": "p-1", "columns": columns, "plannedTasks": [],
                         "archivedTasks": [t for t in chunk if t["status"] == "archived"]},
                "pagination": {"total": len(rows), "page": page,
                               "totalPages": -(-len(rows) // self.page_size)},
            }
        if (method, path) == ("GET", "/api/task-relation/project/p-1"):
            return 200, self.relations
        if method == "GET" and path.startswith("/api/task/by-ticket-id/"):
            number = int(path.rsplit("-", 1)[-1])
            hit = [t for t in self.tasks.values() if t["number"] == number]
            return (200, hit[0]) if hit else (404, {"error": "not found"})
        if method == "PUT" and path.startswith("/api/task/status/"):
            if body["status"] not in ("to-do", "in-progress", "in-review", "done", "planned", "archived"):
                return 400, {"error": f"invalid status {body['status']}"}
            self.tasks[path.rsplit("/", 1)[-1]]["status"] = body["status"]
            return 200, {}
        if (method, path) == ("POST", "/api/task/p-1"):
            number = max(t["number"] for t in self.tasks.values()) + 1
            row = {"id": f"t-new{number}", "number": number, **body,
                   "createdAt": "2026-12-14T00:00:00.000Z"}
            self.tasks[row["id"]] = row
            return 200, row
        if method == "POST" and path.startswith("/api/comment/"):
            self.comments.append((path.rsplit("/", 1)[-1], body["content"]))
            return 200, {}
        if (method, path) == ("POST", "/api/task-relation"):
            for rel in self.relations:
                if rel["relationType"] == body["relationType"] and {rel["sourceTaskId"], rel["targetTaskId"]} == {
                        body["sourceTaskId"], body["targetTaskId"]}:
                    return 409, {"error": "relation exists"}
            self.relations.append({"id": f"r-{len(self.relations) + 1}", **body})
            return 200, self.relations[-1]
        if method == "GET" and path.startswith("/api/task-relation/"):
            tid = path.rsplit("/", 1)[-1]
            return 200, [r for r in self.relations if tid in (r["sourceTaskId"], r["targetTaskId"])]
        if method == "DELETE" and path.startswith("/api/task-relation/"):
            rid = path.rsplit("/", 1)[-1]
            self.relations = [r for r in self.relations if r["id"] != rid]
            return 200, {}
        return 404, {"error": f"no route {method} {path}"}


@pytest.fixture
def kaneo(monkeypatch):
    fake = FakeKaneo()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            code, payload = fake.handle(self.command, url.path, parse_qs(url.query), body, self.headers)
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TEST_KANEO_KEY", "k-secret")
    adapter = tracker.build({
        "kind": "kaneo", "url": f"http://127.0.0.1:{server.server_port}", "project": "ds",
        "api_key_env": "TEST_KANEO_KEY", "alias_pattern": r"^(T\d+)\b",
        "status": {"To Do": "open", "In Progress": "in-progress", "In Review": "review",
                   "Done": "complete", "archived": "closed"},
    })
    yield adapter, fake
    server.shutdown()
    server.server_close()


class TestKaneo:
    def test_slugs(self):
        assert to_slug("To Do") == "to-do"
        assert to_slug("In Review") == "in-review"
        assert to_slug("  QA / Test! ") == "qa-test"
        assert to_slug("in-progress") == "in-progress"

    def test_snapshot(self, kaneo):
        adapter, fake = kaneo
        assert isinstance(adapter, KaneoTracker)
        tasks = adapter.snapshot()
        assert [t["id"] for t in tasks] == ["DS-1", "DS-2", "DS-3"]   # both pages, archived too
        one, two, three = tasks
        assert (one["status"], one["priority"], one["created"]) == ("in-progress", "high", "2026-12-10")
        assert one["url"].endswith("/dashboard/workspace/ws-1/project/p-1/task/t-a")
        assert two["blockers"] == ["DS-1"] and two["priority"] is None
        assert three["status"] == "archived"
        assert fake.requests.count(("GET", "/api/task/tasks/p-1")) == 2

    def test_statuses_are_column_slugs(self, kaneo):
        adapter, _fake = kaneo
        assert adapter.to_llpm_status("in-progress") == ("in-progress", None)
        assert adapter.to_llpm_status("In Progress") == ("in-progress", None)
        assert adapter.to_llpm_status("archived") == ("closed", None)
        assert adapter.to_tracker_status("review") == "in-review"

    def test_the_whole_path_through_a_board(self, kaneo, tmp_path):
        adapter, fake = kaneo
        docs = tmp_path / "docs"
        (docs / "tickets").mkdir(parents=True)
        store = LocalDirStore(docs)
        store.tracker = adapter
        assert service.pull(store, today=TODAY)["created"] == ["DS-1", "DS-2", "DS-3"]
        assert store.read("DS-3")[1]["status"] == "closed"

        service.set_status(store, "T130", "review", today=TODAY, note="check passed")
        assert fake.tasks["t-b"]["status"] == "in-review"
        assert fake.comments == [("t-b", "check passed")]
        assert store.read("DS-2")[1]["tracker_status"] == "in-review"

        service.blocker_rm(store, "DS-2", "DS-1", today=TODAY)
        assert fake.relations == []
        service.blocker_add(store, "DS-2", "DS-1", today=TODAY)
        assert fake.relations[0]["sourceTaskId"] == "t-a"    # the blocker is the source
        assert fake.relations[0]["targetTaskId"] == "t-b"
        adapter.relate("DS-2", "blocker", "DS-1")            # already there: not an error
        with pytest.raises(tracker.TrackerError, match="opposite 'blocks' relation"):
            adapter.relate("DS-1", "blocker", "DS-2")

    def test_create(self, kaneo):
        adapter, fake = kaneo
        new_id = adapter.create({"title": "T140 wind", "description": "", "status": "to-do",
                                 "priority": "medium"})
        assert new_id == "DS-4"
        assert fake.tasks["t-new4"]["priority"] == "medium"

    def test_refusals_carry_the_trackers_words(self, kaneo, monkeypatch):
        adapter, _fake = kaneo
        with pytest.raises(tracker.TrackerError, match="HTTP 400.*invalid status nowhere"):
            adapter.set_status("DS-1", "nowhere")
        with pytest.raises(tracker.TrackerError, match="HTTP 404"):
            adapter.set_status("DS-99", "done")
        monkeypatch.setenv("TEST_KANEO_KEY", "wrong")
        with pytest.raises(tracker.TrackerError, match="HTTP 401"):
            adapter.comment("DS-1", "x")
        monkeypatch.delenv("TEST_KANEO_KEY")
        with pytest.raises(tracker.TrackerError, match="TEST_KANEO_KEY is not set"):
            adapter.comment("DS-1", "x")

    def test_config_is_checked(self):
        with pytest.raises(tracker.TrackerError, match="needs 'url' and 'project'"):
            tracker.build({"kind": "kaneo", "url": "http://x"})

    def test_unreachable(self, monkeypatch):
        monkeypatch.setenv("TEST_KANEO_KEY", "k")
        adapter = tracker.build({"kind": "kaneo", "url": "http://127.0.0.1:9", "project": "DS",
                                 "api_key_env": "TEST_KANEO_KEY"})
        with pytest.raises(tracker.TrackerError, match="kaneo unreachable"):
            adapter.snapshot()
