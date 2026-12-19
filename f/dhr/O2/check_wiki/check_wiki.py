# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "httpx==0.28.1",
#     "neo4j==5.28.8",
#     "openai==3.51.0",
#     "psycopg[binary]==3.3.9",
#     "wmill==1.875.0",
# ]
# ///
"""O2 stage 4: check how a wiki build is coming on, and save a copy of the wiki so far.

Fix (25 Nov 2026, problem review "O2 wiki folders in Chinese"): some wiki folders came out in
Chinese (WeKnora's folder prompt has only Chinese examples; f/dhr/O2/folders.py explains).
Solution: each check, before the wiki is copied, any folder with Chinese in its name is given
an English name by the build's own model and renamed in WeKnora (or merged into the English
folder beside it that means the same). Only for the build's creator, and only while their
model is already up, so a check never starts a model job or waits for one. The result's
"folders" says what was done.

Asks WeKnora how far each uploaded review has got (read, failed, still waiting) and whether
its wiki builder still has work queued, records that in wiki.documents, and copies every
wiki page, link and page source into the database (so the O2 app shows the wiki as it
grows). It also reports live progress (f/dhr/O2/progress.py): a line in this step's log with
the files read and finished, WeKnora's follow-up jobs left, the wiki's queue, the pages so
far and what the model is doing (from the LLM gateway), the whole run's progress bar, and
the same line in the O2 app.

Model call history (29 Nov 2026): for the build's creator, each check also copies the
build's model calls from the LLM gateway into wiki.model_calls (one row per call: when, the
wiki step, tokens, seconds, outcome); the result's "model_calls" has the totals. When the
build is finished, its stamp is taken off its creator's WeKnora entry (f/dhr/weknora.py).

For a build with the knowledge graph on, it also copies the graph from WeKnora's graph
database into wiki.kg_nodes / wiki.kg_relations (f/dhr/O2/kgraph.py) for the O2 app. If the
graph database can't be read, the check says so in its result and carries on.

The flow runs this every few minutes until the build has been quiet (every review finished,
nothing queued, builder idle) on `quiet_needed` checks in a row. Then, before the build is
marked "built", it checks that nothing is missing (4 Dec 2026, f/dhr/O2/completeness.py:
"calls simply can not be ignored if they were attempted"): a review WeKnora failed, one with
no summary page, or one whose wiki or knowledge-graph work WeKnora gave up on, is run again
in WeKnora and the checks carry on; a review still missing work after `max_reruns` re-runs
fails the build, naming it, instead of it counting as built. Only the build's creator's
checks do this (the re-runs call the model through their WeKnora entry); anyone else's
check leaves a quiet build's status alone. Safe to run on its own at any time for any build
you made: for a finished build, f/dhr/O2/repair runs it after starting the model.

Model stalls (12 Dec 2026). Problem: from 9 to 12 Dec the DHRC-100 build got no model answers
at all (its Blythe jobs were stuck behind forgotten ones in SLURM's queue), yet every check
only said "waiting for a Blythe GPU", the build kept saying "building", and after 7 days the
flow ran out of time with nobody told. Solution: when WeKnora has kept asking for `stall_hours`
(default 6) with no call answered, the check prints a WARNING line, puts the warning in the
build's status note (the O2 app shows it) and returns it as "model_stalled". The calls are
also copied from where the last check left off, rather than all of them every time.
"""

from __future__ import annotations

import time

from ...db import apply_migrations, connect
from ...llm import calls as llm_calls
from ...llm import describe_gateway, gateway_status
from ...weknora import WeKnora
from ..completeness import describe, settle
from ..folders import ask_model, english_folders, model_is_up
from ..kgraph import copy_graph
from ..progress import FINISHED, build_progress, report
from ..wiki_store import (
    calls_summary,
    get_instance,
    release_build,
    runner,
    save_calls,
    save_wiki,
    set_status,
)


def model_stall(conn, instance_id: str, stall_hours: float, now: float) -> dict | None:
    """{"hours": h, "last_answer": t} when the build's calls have kept coming for stall_hours
    with none answered (the last call within the hour: WeKnora is still asking), else None.
    Reads wiki.model_calls, so run it after the calls are copied."""
    last_ok, last_call, first_call = conn.execute(
        "SELECT extract(epoch FROM max(at) FILTER (WHERE status = 'ok')),"
        " extract(epoch FROM max(at)), extract(epoch FROM min(at))"
        " FROM wiki.model_calls WHERE instance_id = %s",
        (instance_id,),
    ).fetchone()
    if last_call is None or now - float(last_call) > 3600:
        return None  # no calls, or none lately: nothing is waiting for the model
    since = float(last_ok if last_ok is not None else first_call)
    hours = (now - since) / 3600
    if hours < stall_hours:
        return None
    return {"hours": round(hours, 1), "last_answer": float(last_ok) if last_ok else None}


def stall_note(stall: dict, gateway_line: str) -> str:
    return (
        f"WARNING: no model answers for {stall['hours']:g} h while WeKnora keeps asking"
        f" ({gateway_line}). The Blythe job is probably stuck in SLURM's queue: check it with"
        " squeue on Blythe. The checks stop after 60 days; f/dhr/O2/repair carries on after that."
    )


def main(
    instance_id: str,
    quiet_before: int = 0,
    quiet_needed: int = 2,
    max_reruns: int = 6,
    stall_hours: float = 6,
):
    wk = WeKnora()
    with connect() as conn:
        apply_migrations(conn)
        build = get_instance(conn, instance_id)
        # Checking never calls the model, so in the shared space anyone may check any build.
        if not wk.shared and build["created_by"] != runner():
            raise ValueError(
                f"{instance_id} was made by {build['created_by']}: its wiki is in their WeKnora space."
            )
        kb_id = build["kb_id"]
        documents = wk.documents(kb_id)
        by_id = {d.get("id"): d for d in documents}
        # One row per uploaded file (one per review).
        # A file is "completed" only once WeKnora has also finished its knowledge-graph
        # calls, so the quiet checks below wait for the graph too.
        expected = conn.execute(
            "SELECT doc_id, part, knowledge_id FROM wiki.documents WHERE instance_id = %s",
            (instance_id,),
        ).fetchall()
        counts: dict[str, int] = {}
        failed = []
        jobs_left = 0  # WeKnora's follow-up jobs still to run (summary, graph chunks, wiki)
        for doc_id, part, knowledge_id in expected:
            d = by_id.get(knowledge_id)
            status = d.get("parse_status") if d else ("missing" if knowledge_id else "not uploaded")
            counts[status] = counts.get(status, 0) + 1
            if status == "finalizing":
                jobs_left += int((d or {}).get("pending_subtasks_count") or 0)
            if status == "failed":
                failed.append({"doc_id": doc_id, "error": (d or {}).get("error_message")})
            conn.execute(
                "UPDATE wiki.documents SET parse_status = %s,"
                " error_message = COALESCE(%s, error_message)"
                " WHERE instance_id = %s AND doc_id = %s AND part = %s",
                (status, (d or {}).get("error_message") or None, instance_id, doc_id, part),
            )
        gateway = gateway_status(build["model"] or "default")  # the build's own model job
        folders = None
        if build["created_by"] == runner() and model_is_up(gateway):
            try:
                folders = english_folders(
                    wk,
                    kb_id,
                    ask=lambda prompt: ask_model(prompt, build["model"], build["instance_id"]),
                )
                if folders["renamed"] or folders["merged"]:
                    print(
                        f"Folders: {folders['renamed']} renamed and {folders['merged']} merged"
                        " into English (they had Chinese names).",
                        flush=True,
                    )
            except Exception as error:  # never let this stop a check
                folders = {"error": str(error)[:300]}
        # The build's model calls, from the gateway's record (only its creator may read
        # them: the gateway answers with the caller's own calls).
        model_calls = None
        stall = None
        if build["created_by"] == runner():
            try:
                (last_saved,) = conn.execute(
                    "SELECT extract(epoch FROM max(at)) FROM wiki.model_calls"
                    " WHERE instance_id = %s",
                    (instance_id,),
                ).fetchone()
                # Overlap: calls already copied are skipped (save_calls). Two hours (19 Dec
                # 2026; was 10 minutes): "at" is when a call began and the gateway records it
                # when it ends, up to an hour later, so about 1 call in 170 of the 14 Dec
                # DHRC-100 build began before the overlap and was never copied.
                since = float(last_saved) - 7200 if last_saved is not None else None
                fetched = llm_calls(build=instance_id, since=since)
                new = save_calls(conn, instance_id, fetched)
                summary = calls_summary(conn, instance_id)
                model_calls = {"new": new, **{k: v for k, v in summary.items() if k != "steps"}}
                stall = model_stall(conn, instance_id, stall_hours, time.time())
            except Exception as error:  # never let this stop a check
                model_calls = {"error": str(error)[:300]}
        if stall:
            stall["note"] = stall_note(stall, describe_gateway(gateway))
            print(stall["note"], flush=True)
        stats = wk.wiki_stats(kb_id) or {}
        pages = wk.wiki_pages(kb_id)
        n_links = sum(len(p.get("out_links") or []) for p in pages)
        max_pending, max_jobs = conn.execute(
            "SELECT coalesce((stats -> 'progress' ->> 'max_pending')::int, 0),"
            " coalesce((stats -> 'progress' ->> 'max_jobs')::int, 0)"
            " FROM wiki.instances WHERE instance_id = %s",
            (instance_id,),
        ).fetchone()
        progress = build_progress(
            counts,
            stats,
            len(pages),
            n_links,
            describe_gateway(gateway),
            max_pending,
            jobs_left,
            max_jobs,
        )
        saved = save_wiki(conn, instance_id, pages, {**stats, "progress": progress})
        kb_settings = (build["settings"] or {}).get("knowledge_base") or {}
        graph = copy_graph(conn, instance_id, kb_id) if kb_settings.get("knowledge_graph") else None

        all_finished = all(s in FINISHED for s in counts) and bool(expected)
        idle = not stats.get("is_active") and not stats.get("pending_tasks")
        quiet = quiet_before + 1 if all_finished and idle else 0
        done = quiet >= quiet_needed
        completeness = None
        if done and build["created_by"] != runner():
            # Only the creator's check may run reviews again: leave the status alone.
            done, completeness = False, {"skipped": "only the build's creator finishes it"}
        elif done:
            completeness = settle(conn, wk, instance_id, kb_id, max_reruns)
            rounds, reran = conn.execute(
                "SELECT coalesce(max(round), 0), count(DISTINCT doc_id) FROM wiki.repairs"
                " WHERE instance_id = %s",
                (instance_id,),
            ).fetchone()
            if completeness["complete"]:
                notes = []
                if reran:
                    notes.append(f"{reran} review(s) were run again ({rounds} round(s))")
                if not completeness["dead_letters_checked"]:
                    notes.append("WeKnora's records of dropped work couldn't be read")
                set_status(conn, instance_id, "built", "; ".join(notes) or None, finished=True)
                release_build(wk, build)
            elif "rerun" in completeness:
                done, quiet = False, 0
                again = completeness["rerun"]
                print(
                    f"Not finished: running {len(again)} review(s) again in WeKnora"
                    f" (round {completeness['round']}): {describe(again)}",
                    flush=True,
                )
                set_status(
                    conn,
                    instance_id,
                    "building",
                    f"Running {len(again)} review(s) again (round {completeness['round']}):"
                    f" {describe(again, 3)}",
                )
            else:
                stuck = completeness["gave_up"]
                note = (
                    f"{len(stuck)} review(s) still missing work after {max_reruns} re-run(s):"
                    f" {describe(stuck)}"
                )
                print(f"The build failed: {note}", flush=True)
                set_status(conn, instance_id, "failed", note[:2000], finished=True)
                release_build(wk, build)
        else:
            # Keep saying which reviews are being run again while they run.
            (note,) = conn.execute(
                "SELECT status_note FROM wiki.instances WHERE instance_id = %s", (instance_id,)
            ).fetchone()
            keep = note if (note or "").startswith("Running ") else None
            if keep and " · WARNING: " in keep:
                keep = keep.split(" · WARNING: ")[0]
            if stall:
                keep = f"{keep} · {stall['note']}" if keep else stall["note"]
            set_status(conn, instance_id, "building", keep)
    report(progress, 99 if done else None)
    if done:
        print(f"The build is finished: {quiet_needed} quiet checks in a row.", flush=True)
    return {
        "instance_id": instance_id,
        "done": done,
        "quiet": quiet,
        "documents": counts,
        "failed": failed,
        "wiki_pending_tasks": stats.get("pending_tasks"),
        "wiki_active": stats.get("is_active"),
        "pages_by_type": stats.get("pages_by_type"),
        "saved": saved,
        "knowledge_graph": graph,
        "folders": folders,
        "model_calls": model_calls,
        "completeness": completeness,
        "model_stalled": stall,
        "progress": progress["line"],
        "percent": 100 if done else progress["percent"],
    }
