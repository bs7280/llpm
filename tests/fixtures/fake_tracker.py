#!/usr/bin/env python3
"""A stand-in outside tracker with a CLI, for tests of ``[tracker] kind = "command"``.

Its whole state is one JSON file, named by FAKE_TRACKER_STATE::

    {"next": 3, "tasks": [{"number", "title", "state", "body", "blockers", "parent"}],
     "comments": [[number, text]], "calls": ["move 1 In Progress", ...]}

FAKE_TRACKER_REFUSE=<verb> makes that verb fail the way a real tracker refuses:
a message on stderr and a non-zero exit, with nothing changed.
"""
import json
import os
import sys

path = os.environ["FAKE_TRACKER_STATE"]
if os.path.exists(path):
    with open(path) as f:
        state = json.load(f)
else:
    state = {}
state.setdefault("next", 1)
state.setdefault("tasks", [])
state.setdefault("comments", [])
state.setdefault("calls", [])


def save():
    with open(path, "w") as f:
        json.dump(state, f)


def task(number):
    for t in state["tasks"]:
        if str(t["number"]) == str(number):
            return t
    print(f"no task {number}", file=sys.stderr)
    sys.exit(4)


verb, *args = sys.argv[1:]
if os.environ.get("FAKE_TRACKER_REFUSE") == verb:
    print(f"the board said no to {verb}", file=sys.stderr)
    sys.exit(3)
state["calls"].append(" ".join([verb, *args]))

if verb == "snapshot":
    print(json.dumps(state["tasks"]))
elif verb == "create":
    title, body, status = args
    number = state["next"]
    state["next"] += 1
    state["tasks"].append({"number": number, "title": title, "state": status, "body": body,
                           "blockers": [], "parent": None})
    print(f"Created task {number} in the project")
elif verb == "move":
    task(args[0])["state"] = args[1]
elif verb == "link":
    number, kind, other = args
    task(other)
    if kind == "blocker":
        task(number)["blockers"].append(int(other))
    else:
        task(number)["parent"] = int(other)
elif verb == "unlink":
    number, kind, other = args
    if kind == "blocker":
        task(number)["blockers"].remove(int(other))
    else:
        task(number)["parent"] = None
elif verb == "comment":
    task(args[0])
    state["comments"].append([int(args[0]), args[1]])
else:
    print(f"unknown verb {verb}", file=sys.stderr)
    sys.exit(2)
save()
