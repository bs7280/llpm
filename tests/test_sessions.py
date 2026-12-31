"""`llpm show` and the agent log index: asked only when named, and never in the way."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from llpm import sessions
from llpm.__main__ import main


@pytest.fixture
def agentlog():
    """A localhost stand-in for the index's POST /api/touched. Yields (url, requests seen, rows to answer)."""
    seen, rows = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, body))
            answer = json.dumps({"result": rows}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen, rows
    server.shutdown()
    server.server_close()


def test_show_says_nothing_about_sessions_when_no_index_is_named(docs_root, capsys):
    main(["--docs-root", str(docs_root), "show", "FEAT-001"])
    assert "Sessions:" not in capsys.readouterr().out


def test_show_lists_the_sessions_the_index_knows(docs_root, capsys, monkeypatch, agentlog):
    url, seen, rows = agentlog
    rows.append({"session_id": "08a88f8b-8485-4af1-8210-6fbeee7a9097", "title": "Round tests",
                 "roles": "created,mentioned", "last_ts": "2026-12-28T00:13:07.000Z"})
    rows.append({"session_id": "1b97dc20-5e7a-47bd-bd72-57e6ffffe870", "title": None,
                 "first_human_prompt": "review the\nworkers", "roles": "mentioned", "last_ts": "2026-12-27T09:00:00.000Z"})
    monkeypatch.setenv("AGENTLOG_URL", url)
    monkeypatch.setattr(sessions, "repo_root_commit", lambda: "af41854c")
    main(["--docs-root", str(docs_root), "show", "feat-001"])
    out = capsys.readouterr().out
    assert "Sessions:  2 in the agent log" in out
    assert "  08a88f8b  2026-12-28  created,mentioned  Round tests" in out
    assert "  1b97dc20  2026-12-27  mentioned  review the workers" in out  # no title: its first prompt, on one line
    assert out.index("Sessions:") < out.index("## Problem")  # above the body, with the other facts
    assert seen == [("/api/touched", {"kind": "task", "value": ["FEAT-001"], "limit": sessions.LIMIT, "repo": "af41854c"})]


def test_show_asks_for_a_ticket_under_all_its_names(agentlog):
    url, seen, _rows = agentlog
    assert sessions.for_ticket(["DS-379", "T354"], url=url) == []
    assert seen[0][1]["value"] == ["DS-379", "T354"] and "repo" not in seen[0][1]
    assert sessions.show_lines(["DS-379"], environ={"AGENTLOG_URL": url}) == ["Sessions:  - (none in the agent log)"]


def test_an_unreachable_index_costs_one_line_and_show_carries_on(docs_root, capsys, monkeypatch):
    monkeypatch.setenv("AGENTLOG_URL", "http://127.0.0.1:9")  # nothing listens on the discard port
    main(["--docs-root", str(docs_root), "show", "FEAT-001"])
    out = capsys.readouterr().out
    assert "Sessions:  (agent log not reachable:" in out
    assert "## Problem" in out


def test_json_show_is_the_service_shape_and_asks_nothing(docs_root, capsys, monkeypatch, agentlog):
    url, seen, _rows = agentlog
    monkeypatch.setenv("AGENTLOG_URL", url)
    main(["--docs-root", str(docs_root), "show", "FEAT-001", "--json"])
    assert "sessions" not in json.loads(capsys.readouterr().out) and seen == []
