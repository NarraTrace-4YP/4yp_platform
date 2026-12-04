# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "psycopg[binary]==3.3.9",
#     "wmill==1.875.0",
# ]
# ///
"""O2 app: one wiki build's model calls (Wikis tab).

Read-only: the build's rows in wiki.model_calls (copied from the LLM gateway by check_wiki,
or by f/dhr/O2/model_calls for older builds), as totals per wiki step and the latest calls.
The app is public, so an unanswered call shows only the kind of failure; the full error is
in the database.
"""

from __future__ import annotations

from ...db import apply_migrations, connect
from ..wiki_store import calls_summary

LATEST = 500
CALLS_SQL = """
SELECT call_id, at, model, purpose, status, error, seconds, prompt_tokens, completion_tokens,
       run_id, matched
FROM wiki.model_calls WHERE instance_id = %s ORDER BY at DESC, call_id LIMIT %s
"""


def failure(status: str, error: str | None) -> str | None:
    """What went wrong, in a few words (no paths or account details from Blythe)."""
    if status == "ok":
        return None
    if status == "timeout":
        return "no answer in time (waiting for a GPU?)"
    if status == "unavailable":
        return "model unavailable (waiting for a GPU): sent again later"
    text = (error or "").lower()
    if text.startswith("prompt too long"):
        return "prompt too long for the model"
    if "blythe" in text or "slurm" in text or "job" in text:
        return "the model job on Blythe failed"
    return "the model couldn't answer"


def main(instance_id: str):
    with connect() as conn:
        apply_migrations(conn)
        summary = calls_summary(conn, instance_id)
        rows = conn.execute(CALLS_SQL, (instance_id, LATEST)).fetchall()
        matched = sorted(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT matched FROM wiki.model_calls WHERE instance_id = %s",
                (instance_id,),
            )
        )
    calls = [
        {
            "id": r[0],
            "at": r[1].isoformat(),
            "model": r[2],
            "purpose": r[3] or "unknown",
            "status": r[4],
            "failure": failure(r[4], r[5]),
            "seconds": r[6],
            "prompt_tokens": r[7],
            "completion_tokens": r[8],
            "run_id": r[9],
        }
        for r in rows
    ]
    return {**summary, "matched": matched, "latest": calls, "shown": len(calls)}
