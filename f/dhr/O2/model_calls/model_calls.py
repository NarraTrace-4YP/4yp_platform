# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "httpx==0.28.1",
#     "psycopg[binary]==3.3.9",
#     "wmill==1.875.0",
# ]
# ///
"""O2: fetch the model call history of a wiki build.

Added 29 Nov 2026 (Rowan asked for the model call history of each wiki build). Copies the
build's model calls from the LLM gateway's record into wiki.model_calls, one row per call:
when it was sent, the wiki step it was for (writing a page, filing pages into folders,
extracting the knowledge graph...: gateway/purposes.py), tokens in and out, seconds, the
Blythe job, and whether it was answered, failed or timed out. The O2 app's Wikis tab shows
them. No prompts or answers are kept.

Builds started from 29 Nov have their calls tagged by WeKnora (f/dhr/weknora.py), and
check_wiki copies them at every check, so this is only needed for older builds or to fetch
the last few after a build ended. Calls of an older build are matched by its creator, its
model and the time it ran (from created_at to finished_at, or the last time the wiki was
copied): "time", or "time-shared" when another build of theirs on that model ran at the same
time (those calls can't be told apart, so each such build shows them). The gateway only
recorded calls that were answered before 29 Nov, without the wiki step ("unknown").

Only the build's creator can run this: the gateway gives each person only their own calls.
Safe to run again.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ...db import apply_migrations, connect
from ...llm import calls as llm_calls
from ..wiki_store import calls_summary, get_instance, runner, save_calls


def _unix(moment: datetime | None) -> float | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def match_by_time(calls: list[dict], start: float, end: float | None) -> list[dict]:
    """Untagged calls (no build) sent while the build ran."""
    return [
        c
        for c in calls
        if not c.get("build") and c.get("at", 0) >= start and (end is None or c["at"] <= end)
    ]


def main(instance_id: str):
    instance_id = instance_id.strip()
    with connect() as conn:
        apply_migrations(conn)
        build = get_instance(conn, instance_id)
        if build["created_by"] != runner():
            raise ValueError(
                f"{instance_id} was made by {build['created_by']}: only they can fetch its"
                " model calls (the LLM gateway gives each person only their own)."
            )
        tagged = llm_calls(build=instance_id)
        new = save_calls(conn, instance_id, tagged, "tag")
        how, overlapping = "tag", []
        if not tagged:
            created_at, finished_at, saved_at = conn.execute(
                "SELECT created_at, finished_at, saved_at FROM wiki.instances"
                " WHERE instance_id = %s",
                (instance_id,),
            ).fetchone()
            start = _unix(created_at)
            end = _unix(finished_at or saved_at)
            model = build["model"] or "default"
            found = match_by_time(llm_calls(model=model, since=start, until=end), start, end)
            # Another build of theirs on the same model at the same time?
            overlapping = [
                row[0]
                for row in conn.execute(
                    "SELECT instance_id FROM wiki.instances WHERE created_by = %s"
                    " AND instance_id <> %s AND model = %s AND created_at <= %s"
                    " AND coalesce(finished_at, saved_at, now()) >= %s",
                    (
                        build["created_by"],
                        instance_id,
                        build["model"],
                        finished_at or saved_at or datetime.now(timezone.utc),
                        created_at,
                    ),
                ).fetchall()
            ]
            how = "time-shared" if overlapping else "time"
            new = save_calls(conn, instance_id, found, how)
        summary = calls_summary(conn, instance_id)
    print(
        f"{instance_id}: {summary['calls']} model calls ({new} new, matched by {how}),"
        f" {summary['failed']} not answered.",
        flush=True,
    )
    return {
        "instance_id": instance_id,
        "new": new,
        "matched": how,
        "shared_with": overlapping,  # builds whose calls can't be told apart from these
        **summary,
    }
