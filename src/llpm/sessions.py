"""Which agent sessions touched a ticket -- read from the agent log index, when one is named.

Optional and read-only. llpm stores nothing about sessions: the agent log index (agentlog)
already knows which transcripts created, edited or mentioned a ticket id, so ``llpm show``
asks it and prints the answer. With ``AGENTLOG_URL`` unset nothing is asked and nothing is
printed; with it set and the service unreachable, one line says so and ``show`` carries on.

CLI-side only, like commit harvesting: it reads a shell's environment and the CWD checkout
(to tell this board's TASK-012 from another repo's), neither of which a server has.
Stdlib only.
"""

from __future__ import annotations

import json
import os
import ssl
import subprocess
import urllib.error
import urllib.request

ENV_URL = "AGENTLOG_URL"
ENV_CA = "AGENTLOG_CA"  # a CA bundle for a privately signed host; SSL_CERT_FILE works too
TIMEOUT = 2.0  # seconds -- `show` must stay quick when the index is down or far away
LIMIT = 8


class Unavailable(Exception):
    """The index was asked and gave no usable answer."""


def repo_root_commit() -> str | None:
    """The CWD repo's root commit -- the name the agent log knows a repo by. None outside git."""
    try:
        result = subprocess.run(
            ["git", "rev-list", "--max-parents=0", "HEAD"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    shas = result.stdout.split()
    return shas[-1] if result.returncode == 0 and shas else None


def for_ticket(ids: list[str], *, url: str, repo: str | None = None, ca: str | None = None,
               limit: int = LIMIT, timeout: float = TIMEOUT) -> list[dict]:
    """Sessions that touched any of ``ids`` (a ticket's id and its aliases), newest first.

    ``repo`` drops sessions known to belong to another repo; ticket ids repeat across boards.
    Raises ``Unavailable`` with a short reason on any failure.
    """
    args = {"kind": "task", "value": ids, "limit": limit}
    if repo:
        args["repo"] = repo
    request = urllib.request.Request(
        f"{url.rstrip('/')}/api/touched", data=json.dumps(args).encode(),
        headers={"Content-Type": "application/json"},
    )
    context = ssl.create_default_context(cafile=ca) if url.startswith("https") else None
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            rows = json.load(response)["result"]
    except urllib.error.HTTPError as exc:
        raise Unavailable(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Unavailable(str(getattr(exc, "reason", exc))) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise Unavailable("unexpected answer") from exc
    if not isinstance(rows, list):
        raise Unavailable("unexpected answer")
    return rows


def show_lines(ids: list[str], environ=None) -> list[str]:
    """The ``Sessions:`` block for ``llpm show``; [] when no index is named."""
    env = os.environ if environ is None else environ
    url = env.get(ENV_URL)
    if not url:
        return []
    try:
        rows = for_ticket(ids, url=url, repo=repo_root_commit(), ca=env.get(ENV_CA) or None)
    except Unavailable as exc:
        return [f"Sessions:  (agent log not reachable: {exc})"]
    if not rows:
        return ["Sessions:  - (none in the agent log)"]
    more = "+" if len(rows) >= LIMIT else ""
    lines = [f"Sessions:  {len(rows)}{more} in the agent log, newest first (id, last touched, how, title)"]
    for row in rows:
        title = " ".join(str(row.get("title") or row.get("first_human_prompt") or "").split())[:70]
        lines.append(
            f"  {str(row.get('session_id'))[:8]}  {str(row.get('last_ts') or '')[:10]}  "
            f"{row.get('roles') or '-'}  {title}".rstrip()
        )
    return lines
