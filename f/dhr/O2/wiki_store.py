"""O2 stages 1-4, shared: a record of each wiki build in the database (schema wiki).

WeKnora holds the live wiki. save_wiki() copies every page, its links and the reviews it
was built from into wiki.pages / wiki.links / wiki.page_sources, replacing the build's
previous copy in one transaction, so the O2 app and later analysis read a consistent
snapshot that stays put if WeKnora's copy changes or is deleted.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone


def new_instance_id(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return f"wiki-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def runner() -> str:
    return os.environ.get("WM_USERNAME") or os.environ.get("USER") or "local"


def flow_job_id() -> str | None:
    return (
        os.environ.get("WM_ROOT_FLOW_JOB_ID")
        or os.environ.get("WM_FLOW_JOB_ID")
        or os.environ.get("WM_JOB_ID")
    )


UNFINISHED = ("created", "uploading", "building")


def entry_lock(conn, user: str) -> None:
    """Holds `user`'s WeKnora-entry lock until the current transaction ends (call it inside
    `with conn.transaction():`), so two of their builds can't switch their one WeKnora
    entry to different models at once (f/dhr/weknora.py model_entry)."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"weknora-entry:{user}",))


def release_build(wk, build: dict) -> bool:
    """Takes a finished (or failed, or deleted) build's stamp off its WeKnora model entry, so
    later calls through the entry aren't recorded against it (f/dhr/weknora.py
    release_entry). Never raises: a stamp left behind only mislabels later calls."""
    entry_id = ((build.get("settings") or {}) if isinstance(build, dict) else {}).get(
        "weknora_model_id"
    )
    try:
        return wk.release_entry(entry_id, build["instance_id"])
    except Exception as error:  # noqa: BLE001
        print(f"Couldn't take the build's stamp off its WeKnora entry: {error}", flush=True)
        return False


def save_calls(conn, instance_id: str, calls: list[dict], matched: str = "tag") -> int:
    """Copies the gateway's records of a build's model calls (f/dhr/llm.py calls) into
    wiki.model_calls; ones already there are skipped. Returns how many were new."""
    new = 0
    for c in calls:
        row = conn.execute(
            "INSERT INTO wiki.model_calls (instance_id, call_id, at, model, purpose, status,"
            " error, seconds, prompt_tokens, completion_tokens, run_id, matched, prompt)"
            " VALUES (%s, %s, to_timestamp(%s), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING 1",
            (
                instance_id,
                c["id"],
                c.get("at") or 0,
                c.get("model"),
                c.get("purpose"),
                c.get("status") or "ok",
                c.get("error"),
                c.get("seconds"),
                int(c.get("prompt_tokens") or 0),
                int(c.get("completion_tokens") or 0),
                c.get("run_id"),
                matched,
                c.get("prompt"),
            ),
        ).fetchone()
        new += bool(row)
    return new


# Per call: answered later means a call not answered (the model was unavailable, say) whose
# prompt was sent again and answered (4 Dec 2026: WeKnora sends such calls again until they
# are). Calls recorded before then have no prompt fingerprint, so each unanswered one counts
# as never answered.
CALLS_SQL = """
WITH calls AS (
    SELECT c.*, (c.status <> 'ok') AS unanswered,
           (c.status <> 'ok' AND c.prompt IS NOT NULL AND EXISTS (
                SELECT 1 FROM wiki.model_calls a
                WHERE a.instance_id = c.instance_id AND a.prompt = c.prompt
                  AND a.status = 'ok')) AS answered_later
    FROM wiki.model_calls c WHERE c.instance_id = %s
)
SELECT coalesce(purpose, 'unknown'), count(*), count(*) FILTER (WHERE unanswered),
       sum(prompt_tokens), sum(completion_tokens), round(sum(seconds)::numeric, 1),
       min(at), max(at),
       count(*) FILTER (WHERE unanswered AND NOT answered_later),
       count(DISTINCT coalesce(prompt, call_id)) FILTER (WHERE unanswered AND NOT answered_later)
FROM calls GROUP BY 1 ORDER BY 2 DESC
"""


def calls_summary(conn, instance_id: str) -> dict:
    """A build's model calls in short: totals, and per wiki step. failed: calls not answered
    when made; never_answered: of those, the ones whose prompt was never answered later
    either (distinct prompts), which is the work actually missing."""
    rows = conn.execute(CALLS_SQL, (instance_id,)).fetchall()
    steps = [
        {
            "purpose": r[0],
            "calls": r[1],
            "failed": r[2],
            "prompt_tokens": int(r[3] or 0),
            "completion_tokens": int(r[4] or 0),
            "seconds": float(r[5] or 0),
            "never_answered": int(r[9] or 0),
        }
        for r in rows
    ]
    first = min((r[6] for r in rows), default=None)
    last = max((r[7] for r in rows), default=None)
    return {
        "calls": sum(s["calls"] for s in steps),
        "failed": sum(s["failed"] for s in steps),
        "never_answered": sum(s["never_answered"] for s in steps),
        "prompt_tokens": sum(s["prompt_tokens"] for s in steps),
        "completion_tokens": sum(s["completion_tokens"] for s in steps),
        "first": first.isoformat() if first else None,
        "last": last.isoformat() if last else None,
        "steps": steps,
    }


def builds_in_use(conn, user: str, entry_id: str) -> dict[str, str]:
    """{instance_id: model} of `user`'s unfinished builds through WeKnora entry `entry_id`
    (one build at a time per entry, so per model: f/dhr/weknora.py model_entry)."""
    rows = conn.execute(
        "SELECT instance_id, model FROM wiki.instances WHERE created_by = %s"
        " AND status = ANY(%s) AND settings->>'weknora_model_id' = %s",
        (user, list(UNFINISHED), entry_id),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def set_status(
    conn, instance_id: str, status: str, note: str | None = None, finished: bool = False
):
    conn.execute(
        """
        UPDATE wiki.instances
        SET status = %s, status_note = %s,
            finished_at = CASE WHEN %s THEN now() ELSE finished_at END
        WHERE instance_id = %s
        """,
        (status, note, finished, instance_id),
    )


def get_instance(conn, instance_id: str) -> dict:
    row = conn.execute(
        """
        SELECT instance_id, name, created_by, dataset, reviews, model, weknora_kb_id,
               settings, status
        FROM wiki.instances WHERE instance_id = %s
        """,
        (instance_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"No wiki build {instance_id!r} in wiki.instances")
    keys = (
        "instance_id",
        "name",
        "created_by",
        "dataset",
        "reviews",
        "model",
        "kb_id",
        "settings",
        "status",
    )
    return dict(zip(keys, row))


def doc_ids_by_knowledge(conn, instance_id: str) -> dict[str, str]:
    return dict(
        conn.execute(
            "SELECT knowledge_id, doc_id FROM wiki.documents"
            " WHERE instance_id = %s AND knowledge_id IS NOT NULL",
            (instance_id,),
        ).fetchall()
    )


def _source_doc_ids(page: dict, by_knowledge: dict[str, str], by_file: dict[str, str]) -> set[str]:
    """source_refs are "<knowledge_id>|<document title>" (title = the uploaded file name,
    sometimes without .md)."""
    found = set()
    for ref in page.get("source_refs") or []:
        knowledge_id, _, title = str(ref).partition("|")
        doc_id = by_knowledge.get(knowledge_id) or by_file.get(title) or by_file.get(f"{title}.md")
        if doc_id:
            found.add(doc_id)
    return found


def save_wiki(conn, instance_id: str, pages: list[dict], stats: dict | None) -> dict:
    """Replaces the build's copy of its pages, links and page sources. Returns counts."""
    by_knowledge = doc_ids_by_knowledge(conn, instance_id)
    by_file = dict(
        conn.execute(
            "SELECT file_name, doc_id FROM wiki.documents WHERE instance_id = %s", (instance_id,)
        ).fetchall()
    )
    slugs = {p["slug"] for p in pages if p.get("slug")}
    page_rows, link_rows, source_rows = [], set(), set()
    for p in pages:
        slug = p.get("slug")
        if not slug:
            continue
        page_rows.append(
            (
                instance_id,
                slug,
                p.get("title") or slug,
                p.get("page_type") or "page",
                p.get("status"),
                p.get("summary"),
                p.get("content") or "",
                json.dumps(p.get("aliases") or []),
                json.dumps(p.get("category_path") or []),
                json.dumps(p.get("chunk_refs") or []),
                p.get("version"),
                p.get("created_at"),
                p.get("updated_at"),
            )
        )
        for target in p.get("out_links") or []:
            if target and target != slug:
                link_rows.add((instance_id, slug, target))
        for doc_id in _source_doc_ids(p, by_knowledge, by_file):
            source_rows.add((instance_id, slug, doc_id))
    with conn.transaction():
        conn.execute("DELETE FROM wiki.pages WHERE instance_id = %s", (instance_id,))
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO wiki.pages (instance_id, slug, title, page_type, status, summary,
                    content, aliases, category_path, chunk_refs, version, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                page_rows,
            )
            cur.executemany(
                "INSERT INTO wiki.links (instance_id, source_slug, target_slug) VALUES (%s, %s, %s)",
                sorted(link_rows),
            )
            cur.executemany(
                "INSERT INTO wiki.page_sources (instance_id, slug, doc_id) VALUES (%s, %s, %s)",
                sorted(source_rows),
            )
        conn.execute(
            "UPDATE wiki.instances SET saved_at = now(), stats = %s WHERE instance_id = %s",
            (json.dumps(stats or {}, default=str), instance_id),
        )
    return {
        "pages": len(page_rows),
        "links": len(link_rows),
        "broken_links": sum(1 for _, _, t in link_rows if t not in slugs),
        "page_sources": len(source_rows),
    }
