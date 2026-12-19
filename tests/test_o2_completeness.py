"""O2: no build counts as finished with work missing (4 Dec 2026, f/dhr/O2/completeness.py).

Needs DHR_TEST_DATABASE_URL (an empty test database). WeKnora's task_dead_letters table is made
in the same test database, standing in for WeKnora's own.
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from f.dhr.O2 import completeness, wiki_store


@pytest.fixture
def conn():
    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.db import apply_migrations, connect

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = 'c1'")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS task_dead_letters (id serial, tenant_id bigint,"
            " task_type text, scope text, scope_id text, related_id text, payload jsonb,"
            " last_error text, fail_count int, failed_at timestamptz)"
        )
        conn.execute("DELETE FROM task_dead_letters")
        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews, model,"
            " weknora_kb_id, settings, created_at) VALUES ('c1', 'n', 'me', 'DHRC-100', 'all',"
            " 'm', 'kb1', '{}', now() - interval '2 days')"
        )
        for doc, k, status in (
            ("R1", "k1", "completed"),
            ("R2", "k2", "completed"),
            ("R3", "k3", "failed"),
        ):
            conn.execute(
                "INSERT INTO wiki.documents (instance_id, doc_id, dataset, revision, file_name,"
                " sha256, n_chars, knowledge_id, parse_status, error_message) VALUES ('c1', %s,"
                " 'DHRC-100', 'r', %s, 'h', 10, %s, %s, %s)",
                (doc, f"{doc}.md", k, status, "parser crashed" if status == "failed" else None),
            )
        yield conn


def save_pages(conn, summaries):
    """R2 always has an entity page; each review in `summaries` has its summary page."""
    pages = [
        {
            "slug": "entity/x",
            "title": "X",
            "page_type": "entity",
            "content": "x",
            "out_links": [],
            "source_refs": ["k2|R2.md"],
        }
    ] + [
        {
            "slug": f"summary/{k}",
            "title": doc,
            "page_type": "summary",
            "content": "s",
            "out_links": [],
            "source_refs": [f"{k}|{doc}.md"],
        }
        for doc, k in summaries
    ]
    wiki_store.save_wiki(conn, "c1", pages, {})


def dead_letter(conn, task, knowledge_id, when, scope_id="kb1"):
    conn.execute(
        "INSERT INTO task_dead_letters (task_type, scope, scope_id, related_id, last_error,"
        " fail_count, failed_at) VALUES (%s, 'knowledge_base', %s, %s, 'status 503', 4, %s)",
        (task, scope_id, knowledge_id, when),
    )


class FakeWeKnora:
    def __init__(self):
        self.reparsed = []
        self.summaries = []
        self.redone = []
        self.unfinished = {}  # knowledge id -> calls WeKnora would queue again

    def reparse(self, knowledge_id):
        self.reparsed.append(knowledge_id)
        return {}

    def regenerate_summary(self, knowledge_id):
        self.summaries.append(knowledge_id)
        return {}

    def redo_missing(self, knowledge_id):
        self.redone.append(knowledge_id)
        if self.unfinished is None:
            raise RuntimeError("404 page not found")
        return self.unfinished.get(knowledge_id, 0)


def test_missing_work_is_found_per_review(conn):
    save_pages(conn, [("R1", "k1")])  # R2 has pages but no summary; R3 failed
    now = datetime.now(timezone.utc)
    dead_letter(conn, "chunk:extract", "k1", now)  # R1's graph chunk was given up
    dead_letter(conn, "wiki:ingest", "k9", now, scope_id="other-kb")  # not this build's
    dead_letter(conn, "chunk:extract", "k9", now)  # this knowledge base, but no review
    gaps = completeness.find_gaps(conn, "c1", "kb1", conn)
    assert gaps["dead_letters_checked"]
    by_doc = {g["doc_id"]: g["reasons"] for g in gaps["reviews"]}
    assert set(by_doc) == {"R1", "R2", "R3"}
    assert by_doc["R1"] == ["WeKnora gave up on chunk:extract: status 503"]
    assert by_doc["R2"] == ["no summary page in the wiki"]
    assert by_doc["R3"][0] == "failed in WeKnora: parser crashed"
    assert [e["task_type"] for e in gaps["elsewhere"]] == ["chunk:extract"]

    # Without WeKnora's records, the other two checks still run.
    without = completeness.find_gaps(conn, "c1", "kb1", None)
    assert not without["dead_letters_checked"]
    assert {g["doc_id"] for g in without["reviews"]} == {"R2", "R3"}


def test_reviews_are_run_again_until_nothing_is_missing(conn):
    save_pages(conn, [("R1", "k1"), ("R3", "k3")])
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    dead_letter(conn, "wiki:ingest", "k2", datetime.now(timezone.utc) - timedelta(hours=1))
    wk = FakeWeKnora()
    first = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    assert not first["complete"] and first["round"] == 1
    assert wk.reparsed == ["k2"] and [r["doc_id"] for r in first["rerun"]] == ["R2"]
    (reasons,) = conn.execute(
        "SELECT reasons FROM wiki.repairs WHERE instance_id = 'c1' AND doc_id = 'R2'"
    ).fetchone()
    assert reasons == ["no summary page in the wiki", "WeKnora gave up on wiki:ingest: status 503"]

    # R2 ran again and got its summary; the old dead letter is from before the re-run.
    save_pages(conn, [("R1", "k1"), ("R2", "k2"), ("R3", "k3")])
    assert completeness.settle(conn, wk, "c1", "kb1", wconn=conn)["complete"]
    assert wk.reparsed == ["k2"]

    # A dead letter after the re-run counts again.
    dead_letter(conn, "chunk:extract", "k2", datetime.now(timezone.utc) + timedelta(minutes=1))
    again = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    assert again["round"] == 2 and wk.reparsed == ["k2", "k2"]


def test_a_review_still_missing_work_after_the_limit_fails_the_build(conn):
    save_pages(conn, [("R1", "k1"), ("R3", "k3")])
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    wk = FakeWeKnora()
    for round_ in (1, 2):
        assert (
            completeness.settle(conn, wk, "c1", "kb1", max_reruns=2, wconn=None)["round"] == round_
        )
    stuck = completeness.settle(conn, wk, "c1", "kb1", max_reruns=2, wconn=None)
    assert not stuck["complete"] and [r["doc_id"] for r in stuck["gave_up"]] == ["R2"]
    assert wk.reparsed == ["k2", "k2"]
    assert "R2 (no summary page in the wiki)" in completeness.describe(stuck["gave_up"])


def test_only_the_missed_calls_of_a_review_are_repeated(conn):
    save_pages(conn, [("R1", "k1"), ("R2", "k2"), ("R3", "k3")])
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    dead_letter(conn, "chunk:extract", "k1", later)  # one graph chunk given up on
    dead_letter(conn, "chunk:extract", "k2", later)  # a chunk and the summary
    dead_letter(conn, "summary:generation", "k2", later)
    conn.execute(  # failed over a stuck counter, with all its pages written
        "UPDATE wiki.documents SET parse_status = 'failed', error_message = 'task stuck in"
        " finalizing' WHERE instance_id = 'c1' AND doc_id = 'R3'"
    )
    wk = FakeWeKnora()
    wk.unfinished = {"k1": 1, "k2": 2}  # WeKnora finds no unfinished call for k3
    first = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    by_doc = {r["doc_id"]: r["redo"] for r in first["rerun"]}
    assert by_doc == {"R1": "calls", "R2": "calls", "R3": "review"}
    assert wk.redone == ["k1", "k2", "k3"] and wk.reparsed == ["k3"]  # k3: the whole review
    assert wk.summaries == ["k2"]
    saved = dict(
        conn.execute("SELECT doc_id, redo FROM wiki.repairs WHERE instance_id = 'c1'").fetchall()
    )
    assert saved == by_doc
    assert "R1 (missed calls only: WeKnora gave up on chunk:extract" in completeness.describe(
        first["rerun"]
    )

    # A dropped wiki step or a missing summary page still means the whole review.
    conn.execute("DELETE FROM task_dead_letters")
    dead_letter(conn, "wiki:ingest", "k1", later + timedelta(hours=1))
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    second = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    assert {r["doc_id"]: r["redo"] for r in second["rerun"]} == {"R1": "review"}

    # An older WeKnora build without redo-missing: the whole review, as before.
    wk.unfinished = None
    conn.execute("DELETE FROM task_dead_letters")
    dead_letter(conn, "chunk:extract", "k2", later + timedelta(hours=2))
    third = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    assert {r["doc_id"]: r["redo"] for r in third["rerun"]} == {"R2": "review"}
    assert wk.reparsed == ["k3", "k1", "k2"]

    # Nothing is accepted as missing: out of re-runs, the build fails.
    conn.execute("DELETE FROM task_dead_letters")
    dead_letter(conn, "chunk:extract", "k2", later + timedelta(hours=3))
    stuck = completeness.settle(conn, wk, "c1", "kb1", max_reruns=2, wconn=conn)
    assert not stuck["complete"] and [r["doc_id"] for r in stuck["gave_up"]] == ["R2"]


def test_calls_sent_again_and_answered_are_not_counted_as_never_answered(conn):
    calls = [
        {"id": "a", "at": 1, "purpose": "graph", "status": "unavailable", "prompt": "p1"},
        {"id": "b", "at": 2, "purpose": "graph", "status": "ok", "prompt": "p1"},
        {"id": "c", "at": 3, "purpose": "graph", "status": "unavailable", "prompt": "p2"},
        {"id": "d", "at": 4, "purpose": "graph", "status": "unavailable", "prompt": "p2"},
        {"id": "e", "at": 5, "purpose": "page_write", "status": "timeout"},  # before 4 Dec
    ]
    assert wiki_store.save_calls(conn, "c1", calls) == 5
    summary = wiki_store.calls_summary(conn, "c1")
    assert summary["calls"] == 5 and summary["failed"] == 4
    assert summary["never_answered"] == 2  # p2 (once, though sent twice) and the old one
    steps = {s["purpose"]: s for s in summary["steps"]}
    assert steps["graph"]["never_answered"] == 1 and steps["page_write"]["never_answered"] == 1

    from f.dhr.O2.app_backend import get_wikis

    (build,) = [b for b in get_wikis.main()["builds"] if b["instance_id"] == "c1"]
    assert build["n_failed_calls"] == 4 and build["n_never_answered"] == 2
    assert build["n_rerun"] == 0 and build["repair_rounds"] == 0


def test_check_wiki_runs_reviews_again_before_marking_a_build_built(conn, monkeypatch):
    from f.dhr.O2.check_wiki import check_wiki

    class Fake(FakeWeKnora):
        shared = True

        def documents(self, kb_id):
            return [{"id": k, "parse_status": "completed"} for k in ("k1", "k2", "k3")]

        def wiki_stats(self, kb_id):
            return {"is_active": False, "pending_tasks": 0}

        def wiki_pages(self, kb_id):
            return []

        def release_entry(self, entry_id, build):
            return True

    wk = Fake()
    monkeypatch.setattr(check_wiki, "WeKnora", lambda: wk)
    monkeypatch.setattr(check_wiki, "gateway_status", lambda model: {"error": "test"})
    monkeypatch.setattr(check_wiki, "runner", lambda: "me")
    monkeypatch.setattr(check_wiki, "llm_calls", lambda build, since=None: [])
    monkeypatch.setattr(check_wiki, "save_wiki", lambda *a, **k: {"pages": 0})
    monkeypatch.setattr(completeness, "weknora_db", lambda: None)
    save_pages(conn, [("R1", "k1"), ("R3", "k3")])  # R2 is missing its summary page

    first = check_wiki.main("c1", quiet_before=1, quiet_needed=2)
    assert not first["done"] and first["quiet"] == 0
    assert first["completeness"]["round"] == 1 and wk.reparsed == ["k2"]
    build = wiki_store.get_instance(conn, "c1")
    assert build["status"] == "building"
    (note,) = conn.execute(
        "SELECT status_note FROM wiki.instances WHERE instance_id = 'c1'"
    ).fetchone()
    assert note.startswith("Running 1 review(s) again (round 1): R2")
    # Checks while it runs keep the note.
    assert not check_wiki.main("c1", quiet_before=0, quiet_needed=2)["done"]
    (note,) = conn.execute(
        "SELECT status_note FROM wiki.instances WHERE instance_id = 'c1'"
    ).fetchone()
    assert note.startswith("Running 1 review(s) again")

    save_pages(conn, [("R1", "k1"), ("R2", "k2"), ("R3", "k3")])
    done = check_wiki.main("c1", quiet_before=1, quiet_needed=2)
    assert done["done"] and done["completeness"]["complete"]
    row = conn.execute(
        "SELECT status, status_note FROM wiki.instances WHERE instance_id = 'c1'"
    ).fetchone()
    assert row[0] == "built"
    assert "1 review(s) were run again (1 round(s))" in row[1]
    assert "couldn't be read" in row[1]

    # Someone else's check of a quiet build leaves it alone.
    monkeypatch.setattr(check_wiki, "runner", lambda: "someone-else")
    conn.execute("UPDATE wiki.instances SET status = 'building' WHERE instance_id = 'c1'")
    other = check_wiki.main("c1", quiet_before=1, quiet_needed=2)
    assert not other["done"] and "creator" in other["completeness"]["skipped"]


def test_repair_reruns_a_finished_build_and_leaves_a_complete_one(conn, monkeypatch):
    from f.dhr.O2.repair_wiki import repair_wiki

    class Fake(FakeWeKnora):
        def model_entry(self, model, user, in_use, build):
            assert in_use("e1") == {} and build == "c1"
            return {"id": "e1"}

        def release_entry(self, entry_id, build):
            return True

    wk = Fake()
    monkeypatch.setattr(repair_wiki, "WeKnora", lambda: wk)
    monkeypatch.setattr(repair_wiki, "runner", lambda: "me")
    monkeypatch.setattr(repair_wiki, "model_info", lambda model: {"id": model})
    monkeypatch.setattr(completeness, "weknora_db", lambda: None)
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    save_pages(conn, [("R1", "k1"), ("R3", "k3")])
    wiki_store.set_status(conn, "c1", "built", finished=True)

    result = repair_wiki.main("c1")
    assert result["rerun"] == ["R2"] and wk.reparsed == ["k2"] and result["round"] == 1
    assert wiki_store.get_instance(conn, "c1")["status"] == "building"
    with pytest.raises(ValueError, match="still checking"):
        repair_wiki.main("c1")

    save_pages(conn, [("R1", "k1"), ("R2", "k2"), ("R3", "k3")])
    wiki_store.set_status(conn, "c1", "built", finished=True)
    assert repair_wiki.main("c1")["nothing_to_do"]
    assert wiki_store.get_instance(conn, "c1")["status"] == "built"

    monkeypatch.setattr(repair_wiki, "runner", lambda: "someone-else")
    with pytest.raises(ValueError, match="only they can repair it"):
        repair_wiki.main("c1")
    assert json.dumps(result)  # the flow's result is plain JSON


def test_a_review_missing_only_its_summary_has_only_that_redone(conn):
    """9 Dec 2026: 76 reviews of a build 99% done were run again from scratch, many for
    nothing but WeKnora's summary, losing their finished knowledge graph and wiki work."""
    save_pages(conn, [("R1", "k1"), ("R3", "k3")])  # R2 has no summary page
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    now = datetime.now(timezone.utc)
    dead_letter(conn, "summary:generation", "k1", now)  # R1: only its summary was given up
    dead_letter(conn, "summary:generation", "k2", now)  # R2: and its wiki pages are missing
    dead_letter(conn, "summary:generation", "k3", now)  # R3: and part of its graph
    dead_letter(conn, "chunk:extract", "k3", now)
    wk = FakeWeKnora()
    first = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    assert wk.summaries == ["k1"] and wk.reparsed == ["k2", "k3"]
    assert {r["doc_id"]: r["redo"] for r in first["rerun"]} == {
        "R1": "summary",
        "R2": "review",
        "R3": "review",
    }
    rows = dict(
        conn.execute(
            "SELECT doc_id, redo FROM wiki.repairs WHERE instance_id = 'c1' AND round = 1"
        ).fetchall()
    )
    assert rows == {"R1": "summary", "R2": "review", "R3": "review"}
    status = dict(
        conn.execute(
            "SELECT doc_id, parse_status FROM wiki.documents WHERE instance_id = 'c1'"
        ).fetchall()
    )
    assert status == {"R1": "completed", "R2": "pending", "R3": "pending"}
    assert "R1 (summary only: WeKnora gave up on summary:generation" in completeness.describe(
        first["rerun"]
    )


def test_hours_without_a_model_answer_are_a_warning(conn, monkeypatch):
    """9-12 Dec 2026: three days without an answer, reported only as "waiting for a GPU"."""
    from f.dhr.O2.check_wiki import check_wiki

    now = datetime.now(timezone.utc).timestamp()
    hour = 3600
    calls = [{"id": "ok1", "at": now - 10 * hour, "status": "ok", "prompt": "p0"}] + [
        {"id": f"u{n}", "at": now - n * hour, "status": "unavailable", "prompt": f"p{n}"}
        for n in range(9, -1, -1)
    ]
    wiki_store.save_calls(conn, "c1", calls)
    stall = check_wiki.model_stall(conn, "c1", 6, now)
    assert stall["hours"] == pytest.approx(10, abs=0.1)
    assert check_wiki.model_stall(conn, "c1", 12, now) is None  # not that long yet
    assert check_wiki.model_stall(conn, "c1", 6, now + 2 * hour) is None  # WeKnora stopped asking

    class Fake(FakeWeKnora):
        shared = True

        def documents(self, kb_id):
            return [{"id": "k1", "parse_status": "finalizing", "pending_subtasks_count": 3}]

        def wiki_stats(self, kb_id):
            return {"is_active": True, "pending_tasks": 3}

        def wiki_pages(self, kb_id):
            return []

    asked = []
    monkeypatch.setattr(check_wiki, "WeKnora", Fake)
    monkeypatch.setattr(check_wiki, "gateway_status", lambda model: {"error": "test"})
    monkeypatch.setattr(check_wiki, "runner", lambda: "me")
    monkeypatch.setattr(
        check_wiki, "llm_calls", lambda build, since=None: asked.append(since) or []
    )
    monkeypatch.setattr(check_wiki, "save_wiki", lambda *a, **k: {"pages": 0})
    result = check_wiki.main("c1", stall_hours=6)
    assert not result["done"] and result["model_stalled"]["hours"] >= 10
    # Only calls since the last one copied (with a little overlap) are fetched.
    assert asked == [pytest.approx(now - 7200, abs=1)]
    (note,) = conn.execute(
        "SELECT status_note FROM wiki.instances WHERE instance_id = 'c1'"
    ).fetchone()
    assert note.startswith("WARNING: no model answers for") and "squeue" in note

    # An answer arrives: the warning goes.
    wiki_store.save_calls(conn, "c1", [{"id": "ok2", "at": now, "status": "ok", "prompt": "p1"}])
    assert check_wiki.main("c1", stall_hours=6)["model_stalled"] is None
    (note,) = conn.execute(
        "SELECT status_note FROM wiki.instances WHERE instance_id = 'c1'"
    ).fetchone()
    assert note is None


def test_an_undated_dropped_wiki_step_counts_until_the_review_runs_again(conn):
    """16 Dec 2026: WeKnora saved dropped wiki steps with no time (year 1), and the check took
    them for work from before the review last ran, so reviews that lost their wiki step but
    kept a summary page were never run again."""
    save_pages(conn, [("R1", "k1"), ("R2", "k2"), ("R3", "k3")])
    conn.execute("UPDATE wiki.documents SET parse_status = 'completed' WHERE instance_id = 'c1'")
    dead_letter(conn, "wiki:ingest", "k1", datetime(1, 1, 1, tzinfo=timezone.utc))
    wk = FakeWeKnora()
    first = completeness.settle(conn, wk, "c1", "kb1", wconn=conn)
    assert not first["complete"] and wk.reparsed == ["k1"]
    assert [r["doc_id"] for r in first["rerun"]] == ["R1"]

    # Once R1 has run again, the undated record can't be told from the old work: it is done.
    assert completeness.settle(conn, wk, "c1", "kb1", wconn=conn)["complete"]
    assert wk.reparsed == ["k1"]
