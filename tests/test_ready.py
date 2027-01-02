"""Ready tickets, and `llpm next` as one ordering over them (TASK-027).

`list --ready` is the facts; `next` is that list less what the board's
`[dispatch]` settings hold back. Run on both stores, with the settings from the
local file on each and from the board's note on the vault one.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from conftest import FakeStore
from llpm import commands, mcp, parser, service
from llpm.store import LocalDirStore

AC = "## Acceptance Criteria\n\n- [ ] It works\n"
DRONE = "## Goal\n\nTowns load fast.\n\n## Done when\n\n- a Huge town loads in 2 s\n"
DONE_WHEN = '[dispatch]\ncriteria_heading = { task = "Done when" }\n'


@pytest.fixture(params=["local", "vault"])
def store(request, tmp_path):
    """An empty board on each store; its local config file is tmp_path/c.toml."""
    if request.param == "local":
        (tmp_path / "docs" / "tickets").mkdir(parents=True)
        s = LocalDirStore(tmp_path / "docs")
    else:
        s = FakeStore()
    s.local_config = tmp_path / "c.toml"
    return s


def add(store, title, body=AC, *, type="task", status="open", **fields):
    ticket_id = service.create_ticket(store, type, title, body=body, origin="human")["id"]
    if fields:
        service.set_fields(store, ticket_id, fields)
    service.set_status(store, ticket_id, status)
    return ticket_id


def ids(tickets):
    return [t["id"] for t in tickets]


def ready(store, **kw):
    return service.list_tickets(store, ready=True, **kw)


class TestReadyIsTheFacts:
    def test_no_opinion_takes_a_ticket_off_the_list(self, store):
        clean = add(store, "Clean", effort="small")
        bare = add(store, "Bare", body="do it", model_tier=None, requires_human=True)
        assert {t["id"]: t["problems"] for t in ready(store)} == {
            clean: [],
            bare: ["no-ac", "no-effort", "requires-human", "no-tier"],
        }

    def test_only_open_unblocked_tickets(self, store):
        for status in ("draft", "planned", "in-progress", "review", "complete"):
            add(store, status, status=status)
        blocker = add(store, "Blocks")
        blocked = add(store, "Blocked")
        service.blocker_add(store, blocked, blocker)
        assert ids(ready(store)) == [blocker]

    def test_a_card_is_not_listed(self, store):
        card, work = add(store, "Card"), add(store, "Work")
        ref, fm, body = service.read_ticket(store, card)
        store.write(ref, {**fm, "tracker": "kaneo"}, body)
        assert ids(ready(store)) == [work]
        # `next` passes the card over too, and says so when that leaves nothing.
        service.set_status(store, work, "closed")
        assert service.next_report(store) == {"tickets": [], "open": 1, "held_back": {"card": 1}}

    def test_a_ticket_with_unfinished_tickets_below_it(self, store):
        feat = add(store, "Split", body="## Verification\n\n- it all works\n",
                   type="feature", effort="large")
        child = add(store, "Part", effort="small", parent=feat)
        # Still listed, as a fact; the reason is on it.
        assert {t["id"]: t["problems"] for t in ready(store)} == {
            feat: ["open-children"], child: []}
        # `next` hands out the part, never the whole, and lint says why.
        assert ids(service.next_tickets(store, limit=5)) == [child]
        assert [(r["id"], r["problems"]) for r in service.lint_tickets(store)] == [
            (feat, ["open-children"])]
        # With the part finished, the whole is work again (its verification).
        service.set_status(store, child, "complete")
        assert ids(service.next_tickets(store, limit=5)) == [feat]

    def test_after_satisfied(self, store):
        first = add(store, "First")
        second = add(store, "Second")
        service.after_add(store, second, first)
        assert [t["after_satisfied"] for t in ready(store)] == [True, False]
        service.set_status(store, first, "complete")
        assert [(t["id"], t["after_satisfied"]) for t in ready(store)] == [(second, True)]

    def test_the_rest_of_an_entry_is_the_plain_listing(self, store):
        add(store, "One")
        entry = ready(store)[0]
        assert {k: v for k, v in entry.items() if k not in service.READY_FIELDS} == \
            service.list_tickets(store)[0]

    def test_filters(self, store):
        task = add(store, "T", model_tier="light")
        feat = add(store, "F", type="feature", model_tier="heavy")
        untagged = add(store, "U", model_tier=None)
        assert ids(ready(store, type="feature")) == [feat]
        assert sorted(ids(ready(store, type="task,feature"))) == sorted([task, feat, untagged])
        assert sorted(ids(ready(store, tier="light"))) == sorted([task, untagged])

    def test_fields_may_name_the_extra_ones_only_when_ready(self, store):
        ticket_id = add(store, "One")
        assert ready(store, fields=["id", "problems"]) == \
            [{"id": ticket_id, "problems": ["no-effort"]}]
        with pytest.raises(service.Invalid, match="Unknown field"):
            service.list_tickets(store, fields=["problems"])

    def test_another_status_contradicts_it(self, store):
        with pytest.raises(service.Invalid, match="cannot be combined"):
            ready(store, status="draft")


class TestAPlainListReadsNoBodies:
    def test_count(self):
        class Counting(FakeStore):
            bodies = 0

            def read(self, ticket_id):
                self.bodies += 1
                return super().read(ticket_id)

        store = Counting()
        for n in range(3):
            add(store, f"T{n}")
        store.bodies = 0
        service.list_tickets(store, type="task", tier="standard")
        assert store.bodies == 0
        ready(store)
        assert store.bodies == 3


class TestNextIsOneOrderingOverIt:
    @pytest.fixture
    def board(self, store):
        add(store, "No criteria", body="do it")
        add(store, "Human", requires_human=True)
        add(store, "No tier", model_tier=None)
        add(store, "Low", priority="low")
        waits = add(store, "After something open", priority="high")
        add(store, "Feature", type="feature", body="## Verification\n\nrun it\n")
        add(store, "High", priority="high")
        service.after_add(store, waits, "TASK-001")
        return store

    @pytest.mark.parametrize("hold", [None, [], ["no-effort"], ["no-ac"], ["no-tier", "no-ac"]])
    def test_exactly_the_ready_list_less_what_is_held_back(self, board, hold):
        if hold is not None:
            board.local_config.write_text(f"[dispatch]\nhold_back = {json.dumps(hold)}\n")
        held = set(parser.DISPATCH_HOLD_BACK if hold is None else hold)
        rank = {"high": 0, "medium": 1, "low": 2}
        for type in (None, "task", "task,feature"):
            expected = sorted(
                (t for t in ready(board, type=type) if not held & set(t["problems"])),
                key=lambda t: (rank[t["priority"]],
                               rank[t["top_parent_priority"] or t["priority"]],
                               not t["after_satisfied"], t["id"]),
            )
            assert ids(service.next_tickets(board, type=type, limit=99)) == ids(expected)

    def test_type_task_returns_only_tasks(self, board):
        picked = service.next_tickets(board, type="task", limit=99)
        assert picked and {t["type"] for t in picked} == {"task"}
        # The default is unchanged: features are still offered.
        assert "feature" in {t["type"] for t in service.next_tickets(board, limit=99)}

    def test_an_unknown_reason_is_named(self, store):
        store.local_config.write_text('[dispatch]\nhold_back = ["no-efort"]\n')
        with pytest.raises(service.Invalid, match="no-efort.*Known reasons: open-children, no-ac, no-effort"):
            service.next_tickets(store)


class TestTheTopParentBreaksTies:
    """TASK-034: a planner sets importance once, on the epic."""

    @staticmethod
    def epic(store, title, priority):
        return add(store, title, type="epic", priority=priority)

    def next(self, store):
        return ids(service.next_tickets(store, type="task", limit=99))

    def test_the_later_ticket_under_the_more_important_epic_comes_first(self, store):
        # Drone Strike's board: every task medium, the epics set on purpose.
        bots, towns = self.epic(store, "Bots", "low"), self.epic(store, "Towns", "low")
        area, launch = self.epic(store, "Area 52", "medium"), self.epic(store, "Launch", "high")
        bot_task = add(store, "A bot", parent=bots)
        town_task = add(store, "A town", parent=towns)
        area_task = add(store, "A base", parent=area)
        launch_task = add(store, "Ship it", parent=launch)
        assert self.next(store) == [launch_task, area_task, bot_task, town_task]

    def test_the_tickets_own_priority_still_comes_first(self, store):
        low, high = self.epic(store, "Someday", "low"), self.epic(store, "Now", "high")
        urgent = add(store, "Urgent", priority="high", parent=low)
        routine = add(store, "Routine", parent=high)
        assert self.next(store) == [urgent, routine]

    def test_a_ticket_with_no_parent_uses_its_own_priority(self, store):
        low, high = self.epic(store, "Someday", "low"), self.epic(store, "Now", "high")
        under_low = add(store, "Under low", parent=low)
        alone = add(store, "Alone")
        under_high = add(store, "Under high", parent=high)
        assert self.next(store) == [under_high, alone, under_low]

    def test_it_comes_before_after(self, store):
        low, high = self.epic(store, "Someday", "low"), self.epic(store, "Now", "high")
        other = add(store, "Other", parent=low)
        first = add(store, "First", parent=high)
        second = add(store, "Second", parent=high)
        service.after_add(store, first, second)  # `first` should follow `second`
        assert self.next(store) == [second, first, other]

    def test_the_top_of_the_chain_counts_and_nothing_between(self, store):
        low, high = self.epic(store, "Someday", "low"), self.epic(store, "Now", "high")
        loud = add(store, "Loud feature", type="feature", priority="high", parent=low)
        quiet = add(store, "Quiet feature", type="feature", priority="low", parent=high)
        under_loud = add(store, "Under loud", parent=loud)
        under_quiet = add(store, "Under quiet", parent=quiet)
        assert self.next(store) == [under_quiet, under_loud]
        tops = {t["id"]: (t["top_parent"], t["top_parent_priority"]) for t in ready(store)}
        assert tops[under_quiet] == (high, "high") and tops[quiet] == (high, "high")
        assert tops[high] == (None, None)

    def test_a_feature_with_nothing_above_it_is_the_top(self, store):
        feat = add(store, "Feature", type="feature", priority="high")
        task = add(store, "Part", parent=feat)
        assert ready(store, type="task", fields=["id", "top_parent", "top_parent_priority"]) == [
            {"id": task, "top_parent": feat, "top_parent_priority": "high"}]

    def test_the_chain_ends_at_the_edge_of_the_board_and_where_a_loop_closes(self):
        board = {
            "A": {"id": "A", "parent": "B"},
            "B": {"id": "B", "parent": "GONE"},   # archived: not on the board
            "X": {"id": "X", "parent": "Y"},
            "Y": {"id": "Y", "parent": "X"},
        }
        assert service._top_parent(board["A"], board)["id"] == "B"
        assert service._top_parent(board["B"], board) is None
        assert service._top_parent(board["X"], board)["id"] == "Y"

    def test_a_board_cannot_declare_a_field_by_either_name(self, store):
        store.local_config.write_text('[fields]\ntop_parent = "text"\n')
        with pytest.raises(service.Invalid, match="top_parent: llpm uses that name"):
            ready(store)


class TestTheBoardNamesItsHeading:
    def test_done_when_counts_as_criteria(self, store):
        store.local_config.write_text(DONE_WHEN)
        filled = add(store, "Filled", body=DRONE, effort="small")
        add(store, "Empty", body="## Goal\n\nx\n\n## Done when\n\n_what proves it_\n", effort="small")
        assert [(r["title"], r["problems"]) for r in service.lint_tickets(store)] == \
            [("Empty", ["no-ac"])]
        assert ids(service.next_tickets(store, limit=9)) == [filled]

    def test_a_board_that_names_none_is_as_before(self, store):
        add(store, "Filled", body=DRONE, effort="small")
        assert service.lint_tickets(store)[0]["problems"] == ["no-ac"]

    def test_a_type_it_does_not_name_keeps_its_own(self, store):
        store.local_config.write_text(DONE_WHEN)
        add(store, "F", type="feature", body="## Verification\n\nrun it\n", effort="small")
        assert service.lint_tickets(store) == []

    def test_from_the_boards_note(self):
        store = FakeStore()
        store.blobs[store.settings_ref] = \
            "---\ndispatch:\n  criteria_heading:\n    task: Done when\n---\n"
        ticket_id = add(store, "Filled", body=DRONE)
        assert ids(service.next_tickets(store)) == [ticket_id]

    @pytest.mark.parametrize("value", ['"Done when"', "{ task = 3 }", '{ task = " " }'])
    def test_a_malformed_one_is_named(self, store, value):
        store.local_config.write_text(f"[dispatch]\ncriteria_heading = {value}\n")
        add(store, "T")
        for call in (service.next_tickets, service.lint_tickets, ready):
            with pytest.raises(service.Invalid, match="criteria_heading must map"):
                call(store)


class TestABoardLikeDroneStrikes:
    """`## Goal` to `## Done when`, no effort on most tickets."""

    def test_both_commands_offer_its_tickets(self, store):
        store.local_config.write_text(DONE_WHEN)
        made = [add(store, f"T{300 + n} wind", body=DRONE) for n in range(4)]
        made.append(add(store, "T310 sized", body=DRONE, effort="large"))
        assert ids(ready(store)) == made
        assert ids(service.next_tickets(store, limit=9)) == made


# -- the three surfaces -------------------------------------------------------

@pytest.fixture
def cli(store, monkeypatch, capsys):
    monkeypatch.setattr(commands, "_resolve_store_and_root", lambda args: (store, None))

    def run(fn, **args):
        fn(SimpleNamespace(**args))
        return capsys.readouterr().out
    return run


class TestCli:
    def test_nothing_ready_says_what_held_each_back(self, store, cli):
        add(store, "A", body="do it")
        add(store, "B", body="do it", model_tier=None)
        add(store, "C", requires_human=True)
        out = cli(commands.cmd_next)
        assert out.startswith("No ready tickets.\nHeld back, of 3 open")
        counts = {line.split()[0]: int(line.split()[1])
                  for line in out.splitlines() if line.startswith("  ")}
        assert counts == {"no-ac": 2, "requires-human": 1, "no-tier": 1}
        assert cli(commands.cmd_next, json=True).strip() == "[]"

    def test_an_empty_board_has_nothing_to_add(self, store, cli):
        assert cli(commands.cmd_next).strip() == "No ready tickets."

    def test_list_ready(self, store, cli):
        first = add(store, "First")
        second = add(store, "Second", effort="small")
        service.after_add(store, second, first)
        out = cli(commands.cmd_list, ready=True)
        assert "First [standard]  (no-effort)" in out
        assert f"Second [standard]  (after: {first})" in out
        data = json.loads(cli(commands.cmd_list, ready=True, json=True))
        assert [(t["problems"], t["after_satisfied"]) for t in data] == \
            [(["no-effort"], True), ([], False)]
        assert [(t["top_parent"], t["top_parent_priority"]) for t in data] == [(None, None)] * 2

    def test_list_ready_names_a_top_parent_of_another_priority(self, store, cli):
        epic = add(store, "Launch", type="epic", priority="high")
        same = add(store, "Also high", type="epic", priority="medium")
        add(store, "Ship it", effort="small", parent=epic)
        add(store, "Polish", effort="small", parent=same)
        out = cli(commands.cmd_list, ready=True, type="task")
        assert f"Ship it [standard]  (under {epic}: high)" in out
        assert "Polish [standard]\n" in out

    def test_next_type(self, store, cli):
        add(store, "F", type="feature", body="## Verification\n\nrun it\n", priority="high")
        task = add(store, "T")
        assert ids(json.loads(cli(commands.cmd_next, type="task", json=True))) == [task]

    def test_the_flags_parse_and_the_help_points_to_the_list(self, capsys):
        from llpm.__main__ import _build_parser
        p, subs = _build_parser()
        args = p.parse_args(["list", "--ready", "--type", "task", "--tier", "light"])
        assert (args.ready, args.type, args.tier) == (True, "task", "light")
        assert p.parse_args(["next", "--type", "task,feature"]).type == "task,feature"
        text = subs.choices["next"].description
        assert "convenience" in text and "a planner set" in text
        assert "llpm list --ready --json" in text


class TestTheRealCommandLine:
    def test_a_project_from_init_to_next(self, tmp_path, monkeypatch, capsys):
        from llpm.__main__ import main
        (tmp_path / ".llpm").mkdir()
        (tmp_path / ".llpm" / "config.toml").write_text(
            f'[store]\nkind = "dir"\nroot = "./llpm"\n\n{DONE_WHEN}')
        monkeypatch.chdir(tmp_path)
        main(["init"])
        main(["create", "task", "Tune towns", "--body", DRONE])
        main(["create", "feature", "Wind", "--priority", "high", "--body", "## Verification\n\nx\n"])
        main(["create", "task", "Vague", "--body", "do it"])
        capsys.readouterr()

        def out(*argv):
            main(list(argv))
            return capsys.readouterr().out

        assert all(i in out("list", "--ready") for i in ("TASK-001", "TASK-002", "FEAT-001"))
        assert "FEAT-001" in out("next")
        only_tasks = out("next", "--type", "task", "-n", "9")
        assert "TASK-001" in only_tasks
        assert "FEAT-001" not in only_tasks and "TASK-002" not in only_tasks
        main(["status", "TASK-001", "in-progress"])
        capsys.readouterr()
        assert "no-ac               1" in out("next", "--type", "task")
        config = out("config")
        assert '"task": "Done when", "feature": "Verification"}  (from the local file)' in config
        assert 'hold_back = ["open-children", "no-ac", "requires-human", "no-tier"]  (default)' in config


class TestApiAndMcp:
    def test_api(self, store):
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient
        from llpm import api
        feat = add(store, "F", type="feature", priority="high", body="## Verification\n\nx\n")
        task = add(store, "T")
        client = TestClient(api.make_app(lambda repo: store))
        listed = client.get("/demo/tickets?ready=true").json()
        assert ids(listed) == [feat, task] and listed[1]["problems"] == ["no-effort"]
        assert (listed[1]["top_parent"], listed[1]["top_parent_priority"]) == (None, None)
        assert ids(client.get("/demo/tickets?ready=true&type=task").json()) == [task]
        assert "problems" not in client.get("/demo/tickets").json()[0]
        assert ids(client.get("/demo/next?type=task&limit=9").json()) == [task]
        assert client.get("/demo/tickets?ready=true&tier=huge").status_code == 422

    def test_mcp(self, store):
        add(store, "F", type="feature", priority="high", body="## Verification\n\nx\n")
        task = add(store, "T")
        session = mcp.Session(store)

        def call(name, **arguments):
            reply = session.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments}})
            return json.loads(reply["result"]["content"][0]["text"])

        listed = call("list_tickets", ready=True, type="task")
        assert ids(listed) == [task]
        assert (listed[0]["problems"], listed[0]["after_satisfied"]) == (["no-effort"], True)
        assert listed[0]["top_parent"] is None
        assert ids(call("next_tickets", type="task", limit=9)) == [task]
