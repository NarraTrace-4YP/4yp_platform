"""O2: no build counts as finished with work missing (4 Dec 2026).

Problem (Rowan, 4 Dec 2026): the DHRC-100 build was marked "built" with 31 of its 100
reviews giving no wiki page at all, only 33 summary pages, and part of its knowledge graph
missing. Why: during a 15-hour wait for a GPU, WeKnora used up each review's few retries and
dropped the work, recording it only in its own task_dead_letters table, while still counting
each review as done; the pipeline believed it. Rowan: "calls simply can not be ignored if
they were attempted, the pipeline needs to retry them until all calls are completed".

Two fixes work together. Our WeKnora build no longer drops work while the model is
unavailable (server/weknora-app/narratrace.patch, with the gateway's "model unavailable"
answer). And before a build is marked built, check_wiki asks this module what is missing:

- a review WeKnora failed (parse_status "failed");
- a review with no summary page in the saved wiki (WeKnora writes one per review, so none
  means its wiki step never finished);
- work WeKnora gave up on for a review (its task_dead_letters, since the review last ran:
  the wiki step, knowledge-graph chunks, the summary...).

Each such review is run again in WeKnora (POST /knowledge/{id}/reparse, which redoes its
chunks, knowledge graph and wiki pages), recorded in wiki.repairs, and the build keeps
building. Only the summary is redone (POST /knowledge/{id}/regenerate-summary) for a review
whose only missing work is WeKnora's summary of it (12 Dec 2026): on 9 Dec the DHRC-100 build
was 99% done when 76 reviews were run again from scratch, many of them for nothing but that
summary, which threw away their finished knowledge graph and wiki work and sent tens of
thousands of calls back to a model then waiting days for a GPU. A review still missing work after MAX_RERUNS re-runs fails the build, saying
which reviews and why, rather than counting it built.

Reading task_dead_letters needs the pipeline's database login to read two tables of
WeKnora's database (postgres/weknora-init.sh grants it). If it can't, the other two checks
still run and the result says the third couldn't.
"""

from __future__ import annotations

import json
from datetime import timezone

MAX_RERUNS = 3  # times one review is run again before the build fails instead

# WeKnora's task for a review's summary (its description; not the wiki's summary page, which
# the wiki step writes). Work given up on of this kind alone is redone by itself.
SUMMARY_TASK = "summary:generation"


def weknora_db():
    """A read-only look at WeKnora's own database (same server, database "weknora"), with the
    pipeline's login. None if it can't be reached."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    from ..settings import database_url

    try:
        return psycopg.connect(make_conninfo(database_url(), dbname="weknora"), autocommit=True)
    except Exception as error:  # noqa: BLE001 - the caller says the check couldn't run
        print(f"Can't read WeKnora's records of dropped work: {error}", flush=True)
        return None


def dead_letters(wconn, kb_id: str, knowledge_ids: list[str]) -> list[dict]:
    """WeKnora's record of work it gave up on, for this knowledge base or its reviews."""
    rows = wconn.execute(
        "SELECT task_type, related_id, scope_id, left(last_error, 300), fail_count, failed_at"
        " FROM task_dead_letters"
        " WHERE scope_id = %s OR related_id = ANY(%s) ORDER BY failed_at",
        (kb_id, knowledge_ids),
    ).fetchall()
    keys = ("task_type", "knowledge_id", "scope_id", "error", "attempts", "failed_at")
    return [dict(zip(keys, r)) for r in rows]


def find_gaps(conn, instance_id: str, kb_id: str, wconn=None) -> dict:
    """What the build is missing, per review: {"reviews": [{doc_id, knowledge_id, reasons,
    reruns}], "elsewhere": [work given up on that names no review of this build],
    "dead_letters_checked": bool}. Reads the saved copy of the wiki (save_wiki), so run it
    after a check has saved the pages."""
    docs = conn.execute(
        """
        SELECT d.doc_id, min(d.knowledge_id), bool_or(d.parse_status = 'failed'),
               max(d.error_message), min(i.created_at),
               EXISTS (SELECT 1 FROM wiki.page_sources s JOIN wiki.pages p USING (instance_id, slug)
                       WHERE s.instance_id = d.instance_id AND s.doc_id = d.doc_id
                         AND p.page_type = 'summary'),
               (SELECT max(r.at) FROM wiki.repairs r
                WHERE r.instance_id = d.instance_id AND r.doc_id = d.doc_id),
               (SELECT count(*) FROM wiki.repairs r
                WHERE r.instance_id = d.instance_id AND r.doc_id = d.doc_id)
        FROM wiki.documents d JOIN wiki.instances i USING (instance_id)
        WHERE d.instance_id = %s GROUP BY d.instance_id, d.doc_id ORDER BY d.doc_id
        """,
        (instance_id,),
    ).fetchall()
    by_knowledge = {}
    gaps: dict[str, dict] = {}

    def gap(doc_id, knowledge_id, reruns, reason, summary_only=False):
        entry = gaps.setdefault(
            doc_id,
            {
                "doc_id": doc_id,
                "knowledge_id": knowledge_id,
                "reasons": [],
                "reruns": reruns,
                "redo": "summary",
            },
        )
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)
        if not summary_only:
            entry["redo"] = "review"  # anything but the summary: run the whole review again

    for doc_id, knowledge_id, failed, error, created, has_summary, rerun_at, reruns in docs:
        since = rerun_at or created
        by_knowledge[knowledge_id] = (doc_id, since, reruns)
        if not knowledge_id:
            gap(doc_id, None, reruns, "never uploaded to WeKnora")
            continue
        if failed:
            gap(doc_id, knowledge_id, reruns, f"failed in WeKnora: {(error or '?')[:200]}")
        if not has_summary:
            gap(doc_id, knowledge_id, reruns, "no summary page in the wiki")

    elsewhere = []
    checked = wconn is not None
    if checked:
        try:
            letters = dead_letters(wconn, kb_id, [k for k in by_knowledge if k])
        except Exception as error:  # noqa: BLE001 - e.g. the grant isn't there yet
            print(f"Can't read WeKnora's records of dropped work: {error}", flush=True)
            letters, checked = [], False
        for letter in letters:
            found = by_knowledge.get(letter["knowledge_id"])
            if found is None:
                elsewhere.append({k: str(v) for k, v in letter.items()})
                continue
            doc_id, since, reruns = found
            failed_at = letter["failed_at"]
            if failed_at is not None and failed_at.tzinfo is None:
                failed_at = failed_at.replace(tzinfo=timezone.utc)  # WeKnora writes UTC
            if since is not None and failed_at is not None and failed_at < since:
                continue  # before the review last ran: that work was done again
            gap(
                doc_id,
                letter["knowledge_id"],
                reruns,
                f"WeKnora gave up on {letter['task_type']}: {(letter['error'] or '?')[:160]}",
                summary_only=letter["task_type"] == SUMMARY_TASK,
            )
    return {
        "reviews": sorted(gaps.values(), key=lambda g: g["doc_id"]),
        "elsewhere": elsewhere,
        "dead_letters_checked": checked,
    }


def rerun(conn, wk, instance_id: str, reviews: list[dict]) -> int:
    """Runs each review again in WeKnora and records it in wiki.repairs. Returns the round.
    A review with review["redo"] == "summary" only has its summary made again; any other is
    run through WeKnora again from the start."""
    (last,) = conn.execute(
        "SELECT coalesce(max(round), 0) FROM wiki.repairs WHERE instance_id = %s",
        (instance_id,),
    ).fetchone()
    round_ = last + 1
    for review in reviews:
        if not review["knowledge_id"]:
            continue
        summary_only = review.get("redo") == "summary"
        if summary_only:
            wk.regenerate_summary(review["knowledge_id"])
        else:
            wk.reparse(review["knowledge_id"])
        conn.execute(
            "INSERT INTO wiki.repairs (instance_id, round, doc_id, knowledge_id, reasons, redo)"
            " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (
                instance_id,
                round_,
                review["doc_id"],
                review["knowledge_id"],
                json.dumps(review["reasons"]),
                review.get("redo") or "review",
            ),
        )
        if not summary_only:
            conn.execute(
                "UPDATE wiki.documents SET parse_status = 'pending', error_message = NULL"
                " WHERE instance_id = %s AND doc_id = %s",
                (instance_id, review["doc_id"]),
            )
    return round_


_OPEN = object()  # settle's default: open the WeKnora database itself


def settle(
    conn, wk, instance_id: str, kb_id: str, max_reruns: int = MAX_RERUNS, wconn=_OPEN
) -> dict:
    """What check_wiki does once WeKnora is quiet: {"complete": True} when nothing is missing;
    else re-runs what it can ({"complete": False, "rerun": [...], "round": n}), or, for a
    review already run again max_reruns times, {"complete": False, "gave_up": [...]}: the
    build must then fail, naming them. wconn: WeKnora's database (default: opened here;
    None: don't read it)."""
    opened = wconn is _OPEN
    if opened:
        wconn = weknora_db()
    try:
        gaps = find_gaps(conn, instance_id, kb_id, wconn)
    finally:
        if opened and wconn is not None:
            wconn.close()
    reviews = gaps["reviews"]
    result = {
        "dead_letters_checked": gaps["dead_letters_checked"],
        "elsewhere": gaps["elsewhere"][:20],
    }
    if not reviews:
        return {**result, "complete": True}
    stuck = [r for r in reviews if r["reruns"] >= max_reruns or not r["knowledge_id"]]
    if stuck:
        return {**result, "complete": False, "gave_up": stuck, "missing": reviews}
    round_ = rerun(conn, wk, instance_id, reviews)
    return {**result, "complete": False, "rerun": reviews, "round": round_}


def describe(reviews: list[dict], limit: int = 5) -> str:
    """'Maria - Norfolk ... (no summary page in the wiki); ...' for a status note."""
    shown = [
        f"{r['doc_id']} ({'summary only: ' if r.get('redo') == 'summary' else ''}"
        f"{'; '.join(r['reasons'])[:200]})"
        for r in reviews[:limit]
    ]
    more = f"; and {len(reviews) - limit} more" if len(reviews) > limit else ""
    return "; ".join(shown) + more
