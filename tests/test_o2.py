"""O2: review Markdown, the WeKnora client and saving a wiki (no WeKnora or Blythe needed)."""

import json

import httpx
import pytest

from f.dhr.O2 import reviews, wiki_store
from f.dhr.O2.instructions import CONTENT, EXTRACTION
from f.dhr.weknora import WeKnora, WeKnoraError


def block(position, page, kind, text, section="/s/1", html=""):
    return {
        "block_id": f"/page/{page}/{kind}/{position}",
        "position": position,
        "page": page,
        "block_type": kind,
        "section_id": section,
        "html": html,
        "text": text,
    }


def test_a_paragraph_split_by_a_page_break_is_joined_and_its_footnote_follows():
    blocks = [
        block(0, 0, "SectionHeader", "Background", section="/s/1"),
        block(1, 0, "Text", "Mary told her GP about the"),
        block(2, 0, "Footnote", "1 General practitioner."),
        block(3, 1, "Text", "abuse in March 2017.1"),
        block(4, 1, "Text", "A new paragraph."),
    ]
    text, joins = reviews.render_markdown("Mary - Bromley", blocks, {"/s/1": 1})
    assert joins == 1
    assert (
        "Mary told her GP about the abuse in March 2017.1\n\nFootnote: 1 General practitioner."
        in text
    )
    assert text.index("Footnote") < text.index("A new paragraph.")
    assert text.startswith("# Mary - Bromley\n\n## Background")


def test_complete_sentences_capitals_and_other_sections_are_not_joined():
    blocks = [
        block(0, 0, "Text", "The review ended."),
        block(1, 1, "Text", "and so on"),
        block(2, 1, "Text", "No full stop here"),
        block(3, 2, "Text", "The next page starts a sentence."),
        block(4, 2, "Text", "Different section, cut"),
        block(5, 3, "Text", "off here.", section="/s/2"),
        block(6, 3, "Text", "Same page, no stop"),
        block(7, 3, "Text", "lower case but same page."),
    ]
    _, joins = reviews.join_split_paragraphs(blocks)
    assert joins == 0


def test_a_paragraph_over_three_pages_joins_twice():
    blocks = [block(0, 0, "Text", "one"), block(1, 1, "Text", "two"), block(2, 2, "Text", "three.")]
    out, joins = reviews.join_split_paragraphs(blocks)
    assert joins == 2 and [b["text"] for b in out] == ["one two three."]


def test_headings_keep_their_depth_and_carry_the_template_section():
    blocks = [
        block(0, 0, "SectionHeader", "1. Introduction", section="/a"),
        block(1, 0, "SectionHeader", "1.1 Scope", section="/b"),
        block(2, 0, "TableOfContents", "Contents ... 3", section="/b"),
        block(3, 0, "Table", "x", section="/b", html="<table><tr><td>x</td></tr></table>"),
    ]
    labels = {"document": "Overview report", "sections": {"/b": "Terms of reference"}}
    text, _ = reviews.render_markdown("R", blocks, {"/a": 1, "/b": 2}, labels, "dhr-2016")
    assert "Report template (2016 guidance): Overview report" in text
    assert (
        "## 1. Introduction\n\n### 1.1 Scope\n\nTemplate section (2016 guidance): Terms of reference"
        in text
    )
    assert "Contents" not in text and "<table>" in text


def test_a_template_section_is_not_repeated_for_subsections_mapped_the_same():
    blocks = [
        block(0, 0, "SectionHeader", "2. Chronology", section="/a"),
        block(1, 0, "SectionHeader", "2.1 2017", section="/b"),
        block(2, 0, "SectionHeader", "3. Analysis", section="/c"),
    ]
    labels = {
        "document": None,
        "sections": {"/a": "Chronology", "/b": "Chronology", "/c": "Analysis"},
    }
    text, _ = reviews.render_markdown("R", blocks, {"/a": 1, "/b": 2, "/c": 1}, labels, "dhr-2016")
    assert text.count("Template section (2016 guidance): Chronology") == 1
    assert "Template section (2016 guidance): Analysis" in text


def test_review_choices_are_checked():
    with pytest.raises(ValueError):
        reviews.check_choices("DHRC-200", "pilot", None)
    with pytest.raises(ValueError):
        reviews.check_choices("both", "chosen", [])
    with pytest.raises(ValueError):
        reviews.check_choices("both", "all", None, "dhr-2020")
    assert len(reviews.PILOT_REVIEWS) == 10


def test_the_default_instructions_fit_weknoras_limit():
    assert len(EXTRACTION.encode()) <= 4000 and len(CONTENT.encode()) <= 4000


@pytest.fixture(autouse=True)
def gateway_key_stand_in(monkeypatch):
    """model_entry asks the LLM gateway for the runner's key (1 Dec 2026); not in tests."""
    from f.dhr import weknora

    monkeypatch.setattr(weknora, "gateway_key", lambda: "ntk_runner_sig")


def fake_weknora(handler, shared=False):
    return WeKnora(
        key="k",
        base_url="http://wk/api/v1",
        shared=shared,
        client=httpx.Client(
            base_url="http://wk/api/v1",
            transport=httpx.MockTransport(handler),
            headers={"X-API-Key": "k"},
        ),
    )


def test_in_the_shared_space_only_the_runners_own_model_entry_is_used():
    models = [
        {
            "id": "m1",
            "name": "Qwen/Qwen3.8-27B-FP8",
            "display_name": "Qwen (rshields2004)",
            "type": "KnowledgeQA",
        },
        {
            "id": "m2",
            "name": "Qwen/Qwen3.8-27B-FP8",
            "display_name": "Qwen (markcoding05)",
            "type": "KnowledgeQA",
        },
    ]
    wk = fake_weknora(
        lambda r: httpx.Response(200, json={"success": True, "data": models}), shared=True
    )
    assert wk.chat_model("Qwen/Qwen3.8-27B-FP8", user="markcoding05")["id"] == "m2"
    assert wk.chat_model("Qwen/Qwen3.8-27B-FP8", user="rshields2004")["id"] == "m1"
    with pytest.raises(WeKnoraError, match="no model entry of yours"):
        wk.chat_model("Qwen/Qwen3.8-27B-FP8", user="someone_else")


def test_the_shared_key_comes_first(monkeypatch):
    from f.dhr import weknora

    values = {"f/dhr/weknora_api_key": "sk-team", "u/me/weknora_api_key": "sk-mine"}
    monkeypatch.delenv("WEKNORA_API_KEY", raising=False)
    monkeypatch.setenv("WM_USERNAME", "me")
    monkeypatch.setattr(weknora, "_variable", lambda path: values.get(path))
    assert weknora.key_source() == ("sk-team", True)
    del values["f/dhr/weknora_api_key"]
    assert weknora.key_source() == ("sk-mine", False)
    del values["u/me/weknora_api_key"]
    with pytest.raises(WeKnoraError, match="No WeKnora API key"):
        weknora.key_source()


def test_the_client_makes_a_wiki_only_knowledge_base_and_finds_the_model():
    seen = {}

    def handler(request):
        assert request.headers["X-API-Key"] == "k"
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": [
                        {"id": "e1", "name": "bge", "type": "Embedding"},
                        {"id": "m1", "name": "Qwen/Qwen3.8-27B-FP8", "type": "KnowledgeQA"},
                    ],
                },
            )
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"success": True, "data": {"id": "kb1"}})

    wk = fake_weknora(handler)
    assert wk.chat_model("Qwen/Qwen3.8-27B-FP8")["id"] == "m1"
    with pytest.raises(WeKnoraError, match="no chat model"):
        wk.chat_model("other")
    assert wk.create_knowledge_base(name="n", description="d", chat_model_id="m1")["id"] == "kb1"
    strategy = seen["body"]["indexing_strategy"]
    assert strategy == {
        "vector_enabled": False,
        "keyword_enabled": False,
        "wiki_enabled": True,
        "graph_enabled": False,
    }
    assert seen["body"]["wiki_config"]["synthesis_model_id"] == "m1"


def test_the_client_pages_through_wiki_pages_and_explains_a_bad_key():
    def handler(request):
        if "stats" in request.url.path:
            return httpx.Response(401, json={"error": "unauthorized"})
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"pages": [{"slug": f"p{page}"}], "total_pages": 2})

    wk = fake_weknora(handler)
    assert [p["slug"] for p in wk.wiki_pages("kb")] == ["p1", "p2"]
    with pytest.raises(WeKnoraError, match="refused the API key"):
        wk.wiki_stats("kb")


def test_page_sources_map_back_to_reviews():
    by_knowledge = {"k1": "Mary - Bromley"}
    by_file = {"Penny - Somerset.md": "Penny - Somerset"}
    page = {"source_refs": ["k1|Mary - Bromley.md", "k9|Penny - Somerset", "zz|unknown"]}
    assert wiki_store._source_doc_ids(page, by_knowledge, by_file) == {
        "Mary - Bromley",
        "Penny - Somerset",
    }
    assert wiki_store.new_instance_id().startswith("wiki-")


def test_choosing_rendering_and_saving_against_a_real_database():
    """Needs DHR_TEST_DATABASE_URL (an empty test database): applies every migration there."""
    import os

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    from f.dhr.db import apply_migrations, connect

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM corpus.dataset_versions WHERE revision IN ('r100', 'rraw')")
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = 'w1'")
        for rev, ds, repo in (
            ("r100", "DHRC-100", "4YP/dhr-corpus-100-copy"),
            ("rraw", "DHRC-RAW", "4YP/dhr-corpus-raw-copy"),
        ):
            conn.execute(
                "INSERT INTO corpus.dataset_versions (revision, repo_id, n_documents, dataset)"
                " VALUES (%s, %s, 2, %s)",
                (rev, repo, ds),
            )
            conn.execute(
                "INSERT INTO corpus.grouped_versions (revision, headings, n_documents,"
                " n_sections, n_blocks, n_skipped) VALUES (%s, 'checked', 1, 1, 2, 0)",
                (rev,),
            )
            docs = ["A - X - 2018_a - DHR"] + (["B - Y - 2019_a - DHR"] if ds == "DHRC-RAW" else [])
            for doc in docs:
                conn.execute(
                    "INSERT INTO corpus.documents VALUES (%s, %s, 'f', 's', 2, 2, '{}')", (rev, doc)
                )
                conn.execute(
                    "INSERT INTO corpus.sections VALUES (%s, %s, '/h', NULL, 1, 'Intro', 0, 1, 0, 1, 1)",
                    (rev, doc),
                )
                conn.execute(
                    "INSERT INTO corpus.blocks VALUES (%s, %s, '/h', 0, 0, 'SectionHeader', '/h', '', 'Intro')",
                    (rev, doc),
                )
                conn.execute(
                    "INSERT INTO corpus.blocks VALUES (%s, %s, '/t', 1, 1, 'Text', '/h', '', %s)",
                    (rev, doc, f"{ds} text."),
                )
        both = reviews.choose_reviews(conn, "both", "all")
        assert [(r["doc_id"][0], r["dataset"]) for r in both] == [
            ("A", "DHRC-100"),
            ("B", "DHRC-RAW"),
        ]
        with pytest.raises(ValueError, match="aren't in"):
            reviews.choose_reviews(conn, "DHRC-100", "pilot")
        f = reviews.review_file(conn, both[0], "dhr-2016")
        assert f["text"] == "# A - X - 2018_a - DHR\n\n## Intro\n\nDHRC-100 text.\n"
        assert f["n_template_labels"] == 0

        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews, model,"
            " settings) VALUES ('w1', 'n', 'me', 'both', 'all', 'm', '{}')"
        )
        conn.execute(
            "INSERT INTO wiki.documents (instance_id, doc_id, dataset, revision, file_name, sha256,"
            " n_chars, knowledge_id) VALUES ('w1', 'A - X - 2018_a - DHR', 'DHRC-100', 'r100',"
            " 'A - X - 2018_a - DHR.md', 'h', 10, 'k1')"
        )
        pages = [
            {
                "slug": "entity/a",
                "title": "A",
                "page_type": "entity",
                "content": "x",
                "out_links": ["concept/c", "entity/a", "missing/page"],
                "source_refs": ["k1|A - X - 2018_a - DHR.md"],
            },
            {
                "slug": "concept/c",
                "title": "C",
                "page_type": "concept",
                "content": "y",
                "out_links": [],
            },
        ]
        assert wiki_store.save_wiki(conn, "w1", pages, {"total_pages": 2}) == {
            "pages": 2,
            "links": 2,
            "broken_links": 1,
            "page_sources": 1,
        }
        assert wiki_store.save_wiki(conn, "w1", pages[1:], {})["pages"] == 1  # replaces the copy
        assert (
            conn.execute("SELECT count(*) FROM wiki.links WHERE instance_id = 'w1'").fetchone()[0]
            == 0
        )
        wiki_store.set_status(conn, "w1", "built", finished=True)
        assert wiki_store.get_instance(conn, "w1")["status"] == "built"


def test_the_app_backends_read_a_saved_wiki():
    import os

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.db import apply_migrations, connect
    from f.dhr.O2.app_backend import get_graph, get_page, get_wikis

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = 'app1'")
        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews, model,"
            " settings) VALUES ('app1', 'n', 'me', 'DHRC-100', 'pilot', 'm', '{}')"
        )
        for part, status in ((1, "completed"), (2, "processing")):
            conn.execute(
                "INSERT INTO wiki.documents (instance_id, doc_id, part, n_parts, dataset, revision,"
                " file_name, sha256, n_chars, knowledge_id, parse_status)"
                " VALUES ('app1', 'R1', %s, 2, 'DHRC-100', 'r', %s, 'h', 5, %s, %s)",
                (part, f"R1 (part {part} of 2).md", f"k{part}", status),
            )
        wiki_store.save_wiki(
            conn,
            "app1",
            [
                {
                    "slug": "a",
                    "title": "A",
                    "page_type": "entity",
                    "content": "see [[b|B]]",
                    "out_links": ["b", "gone"],
                    "source_refs": ["k1|R1.md"],
                },
                {"slug": "b", "title": "B", "page_type": "concept", "content": "y"},
            ],
            {},
        )
    build = next(b for b in get_wikis.main()["builds"] if b["instance_id"] == "app1")
    assert build["n_pages"] == 2 and build["pages_by_type"] == {"entity": 1, "concept": 1}
    assert build["n_reviews"] == 1 and build["n_files"] == 2
    review = build["documents"][0]
    assert review["n_pages"] == 1  # a review uploaded in parts (25 Nov builds) is one row
    assert review["n_chars"] == 10 and review["parse_status"] == "processing"
    graph = get_graph.main("app1")
    assert graph["links"] == [{"source": "a", "target": "b"}] and graph["broken_links"] == 1
    page = get_page.main("app1", "a")
    assert page["sources"] == ["R1"] and [x["slug"] for x in page["links_out"]] == ["b", "gone"]
    assert get_page.main("app1", "b")["links_in"][0]["slug"] == "a"
    assert get_page.main("app1", "nope") is None


def test_progress_moves_from_reading_to_writing():
    from f.dhr.O2 import progress

    reading = progress.build_progress(
        {"completed": 3, "processing": 7}, {"pending_tasks": 0}, 0, 0, None
    )
    assert reading["reviews_done"] == 3 and reading["percent"] < 30
    writing = progress.build_progress(
        {"completed": 10}, {"pending_tasks": 20, "is_active": True}, 50, 80, "model: x", 40
    )
    assert writing["max_pending"] == 40 and 55 < writing["percent"] < 99
    nearly = progress.build_progress(
        {"completed": 9, "failed": 1}, {"pending_tasks": 0}, 90, 200, None, 40
    )
    assert nearly["percent"] == 99 and "(1 failed)" in nearly["line"]
    assert "wiki: nothing waiting" in nearly["line"]


def test_files_waiting_for_follow_up_jobs_count_as_read():
    """WeKnora keeps a file "finalizing" until its summary, graph and wiki jobs have run;
    progress follows those jobs instead of sitting at 5%."""
    from f.dhr.O2 import progress

    start = progress.build_progress({"finalizing": 10}, {"pending_tasks": 10}, 1, 0, None, 10, 2500)
    assert "10 of 10 reviews read by WeKnora, 0 completely done" in start["line"]
    assert "0 of 2,500 follow-up jobs done" in start["line"] and start["percent"] == 15
    assert "wiki: 10 reviews waiting to be written up" in start["line"]
    half = progress.build_progress(
        {"finalizing": 6, "completed": 4}, {"pending_tasks": 6}, 80, 100, None, 10, 1250, 2500
    )
    assert half["max_jobs"] == 2500 and 50 < half["percent"] < 60
    end = progress.build_progress(
        {"completed": 10}, {"pending_tasks": 0}, 200, 300, None, 10, 0, 2500
    )
    assert end["percent"] == 99


def test_the_gateway_line_reads_its_status():
    from f.dhr.llm import describe_gateway

    assert describe_gateway({"error": "can't"}) == "model: can't"
    assert describe_gateway({"user": "me", "run_id": None}).startswith("model: not running yet")
    line = describe_gateway(
        {
            "run_id": "gw-1",
            "slurm_job_id": "123",
            "job_state": "answering",
            "calls_with_the_job": 4,
            "calls_waiting_to_send": 1,
            "usage": {"calls": 1234, "completion_tokens": 56789},
        }
    )
    assert line == (
        "model on Blythe (SLURM job 123): answering, working on 4 calls, 1 about to be sent;"
        " 1,234 calls answered in total"
    )


# --- Parts and knowledge-base settings (25 Nov 2026) ---------------------------------------


def long_review(n_sections=12, paragraphs=6, words=60):
    blocks, levels, position = [], {}, 0
    for s in range(n_sections):
        sid = f"/s/{s}"
        levels[sid] = 1
        blocks.append(block(position, s, "SectionHeader", f"Section {s}", section=sid))
        position += 1
        for p in range(paragraphs):
            blocks.append(
                block(position, s, "Text", " ".join([f"s{s}p{p}"] * words) + ".", section=sid)
            )
            position += 1
    return blocks, levels


def test_a_long_review_is_uploaded_whole():
    blocks, levels = long_review()
    text, _ = reviews.render_markdown("R", blocks, levels)
    assert len(text) > 20_000 and text.startswith("# R\n")
    assert not hasattr(reviews, "split_into_parts")


def test_the_wiki_read_limit_matches_the_server():
    """kb_settings repeats WeKnora's WEKNORA_WIKI_MAX_CONTENT_CHARS (our patched image, 1 Dec
    2026), and it fits the model's window with WeKnora's 32,768-token reply allowance."""
    from pathlib import Path

    import yaml

    from f.dhr.O2.kb_settings import WEKNORA_WIKI_READ_LIMIT
    from gateway.sessions import MODELS

    compose = yaml.safe_load((Path(__file__).parents[1] / "compose.yaml").read_text())
    app = compose["services"]["weknora-app"]
    assert int(app["environment"]["WEKNORA_WIKI_MAX_CONTENT_CHARS"]) == WEKNORA_WIKI_READ_LIMIT
    assert app["build"] == "./server/weknora-app"
    smallest_window = min(m["max_model_len"] for m in MODELS.values())
    # About 4 characters a token, plus 8,000 tokens for WeKnora's own instructions.
    assert WEKNORA_WIKI_READ_LIMIT / 4 + 8_000 + 32_768 <= smallest_window


def test_knowledge_base_settings_are_checked():
    from f.dhr.O2 import kb_settings as ks

    s = ks.check_settings()
    assert "part_chars" not in s and ks.chunking_config(s) == {
        "strategy": "auto",
        "chunk_size": 512,
        "chunk_overlap": 80,
    }
    assert ks.wiki_tuning(s) == {}
    s = ks.check_settings("heading", 2000, 200, ["\n## ", "\n\n"], 10, 4, 4, 2)
    assert ks.chunking_config(s)["separators"] == ["\n## ", "\n\n"]
    assert ks.wiki_tuning(s) == {
        "ingest_batch_size": 10,
        "ingest_map_parallel": 4,
        "ingest_reduce_parallel": 4,
        "ingest_max_inflight": 2,
    }
    for bad, match in [
        ({"chunk_strategy": "semantic"}, "chunk_strategy"),
        ({"chunk_size": 50}, "chunk_size"),
        ({"chunk_overlap": 300}, "half"),
        ({"chunk_separators": [""]}, "separators"),
        ({"ingest_map_parallel": 100}, "ingest_map_parallel"),
        ({"chunk_size": True}, "whole number"),
    ]:
        with pytest.raises(ValueError, match=match):
            ks.check_settings(**bad)


def test_the_client_sends_chunking_and_tuning_settings():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"success": True, "data": {"id": "kb1"}})

    wk = fake_weknora(handler)
    wk.create_knowledge_base(
        name="n",
        description="d",
        chat_model_id="m1",
        chunking_config={"strategy": "heading", "chunk_size": 1000, "chunk_overlap": 100},
        wiki_tuning={"ingest_map_parallel": 4},
    )
    assert seen["body"]["chunking_config"]["strategy"] == "heading"
    assert seen["body"]["wiki_config"]["ingest_map_parallel"] == 4
    wk.create_knowledge_base(name="n", description="d", chat_model_id="m1")
    assert "chunking_config" not in seen["body"]


def test_the_graph_example_passes_weknoras_own_checks():
    """Mirrors validateExtractConfig in WeKnora's internal/handler/knowledgebase.go."""
    from f.dhr.O2 import graph

    cfg = graph.extract_config()
    assert cfg["enabled"] and cfg["text"] and cfg["tags"] and all(cfg["tags"])
    names = [n["name"] for n in cfg["nodes"]]
    assert len(names) == len(set(names)) and all(names)
    assert cfg["relations"]
    for r in cfg["relations"]:
        assert r["node1"] in names and r["node2"] in names
        assert r["type"] in cfg["tags"]  # the example only uses the allowed types
    assert len(cfg["custom_instructions"].encode()) <= 4000
    with pytest.raises(ValueError, match="4,000"):
        graph.extract_config("x" * 4001)


def test_the_graph_is_on_by_default_and_can_be_turned_off():
    from f.dhr.O2 import kb_settings as ks

    on = ks.check_settings()
    assert on["knowledge_graph"] and ks.graph_config(on)["enabled"]
    off = ks.check_settings(knowledge_graph=False)
    assert ks.graph_config(off) is None and off["graph_instructions"] is None
    assert ks.graph_config({}) is None  # a build from before the graph
    with pytest.raises(ValueError, match="true or false"):
        ks.check_settings(knowledge_graph="yes")


def test_the_client_turns_the_graph_on_and_reads_the_graph_database():
    from f.dhr.O2 import graph

    seen = {}

    def handler(request):
        if request.url.path.endswith("/system/info"):
            return httpx.Response(
                200, json={"success": True, "data": {"graph_database_engine": "Not Enabled"}}
            )
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"success": True, "data": {"id": "kb1"}})

    wk = fake_weknora(handler)
    assert wk.graph_database() == "Not Enabled"
    wk.create_knowledge_base(
        name="n", description="d", chat_model_id="m1", extract_config=graph.extract_config()
    )
    assert seen["body"]["indexing_strategy"]["graph_enabled"] is True
    assert seen["body"]["extract_config"]["tags"] == graph.RELATION_TYPES
    wk.create_knowledge_base(name="n", description="d", chat_model_id="m1")
    assert seen["body"]["indexing_strategy"]["graph_enabled"] is False
    assert "extract_config" not in seen["body"]


# --- Knowledge graph copy (25 Nov 2026) ------------------------------------------------------


def test_the_neo4j_label_matches_weknoras():
    from f.dhr.O2 import kgraph

    kb = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
    assert kgraph.label(kb) == "ENTITY0b1c2d3e_4f50_6172_8394_a5b6c7d8e9f0"
    with pytest.raises(ValueError):
        kgraph.label("x` MATCH (n) DETACH DELETE n //")


def test_a_reviews_parts_are_merged_and_reviews_kept_apart():
    from f.dhr.O2 import kgraph

    nodes = [
        {"name": "Adult A", "kg": "k1", "attributes": ["The victim"], "n_chunks": 2},
        {
            "name": "Adult A",
            "kg": "k2",
            "attributes": ["The victim", "Lived in Northtown"],
            "n_chunks": 1,
        },
        {"name": "Adult A", "kg": "k3", "attributes": [], "n_chunks": 1},
        {"name": "GP", "kg": "k1", "attributes": [], "n_chunks": 1},
        {"name": "Stray", "kg": "elsewhere", "attributes": [], "n_chunks": 1},
    ]
    relations = [
        {"source": "Adult A", "target": "GP", "kg": "k1", "type": "Disclosed abuse to"},
        {"source": "Adult A", "target": "GP", "kg": "k2", "type": "Disclosed abuse to"},
        {"source": "Adult A", "target": "Adult A", "kg": "k1", "type": "Lives with"},
    ]
    node_rows, rel_rows = kgraph.merge_graph(nodes, relations, {"k1": "R1", "k2": "R1", "k3": "R2"})
    assert node_rows == [
        ("R1", "Adult A", ["The victim", "Lived in Northtown"], 3, 2),
        ("R1", "GP", [], 1, 1),
        ("R2", "Adult A", [], 1, 1),
    ]
    # k2's relation names a GP that only k1 found, but both are review R1, so it counts once.
    assert rel_rows == [("R1", "Adult A", "GP", "Disclosed abuse to")]


def test_fetch_graph_asks_for_this_knowledge_base_only():
    from f.dhr.O2 import kgraph

    seen = []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, query):
            seen.append(query)
            return (
                [{"name": "x", "kg": "k", "attributes": [], "n_chunks": 0}]
                if "RETURN n.name" in query
                else []
            )

    class Driver:
        def session(self):
            return Session()

    nodes, relations = kgraph.fetch_graph("0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", driver=Driver())
    assert len(nodes) == 1 and relations == []
    assert all("`ENTITY0b1c2d3e_4f50_6172_8394_a5b6c7d8e9f0`" in q for q in seen)


def test_an_unreachable_graph_database_does_not_stop_the_check(monkeypatch):
    from f.dhr.O2 import kgraph

    def unavailable(kb_id):
        raise kgraph.GraphUnavailable("no password")

    monkeypatch.setattr(kgraph, "fetch_graph", unavailable)
    assert kgraph.copy_graph(None, "w", "kb") == {"error": "no password"}


def test_the_knowledge_graph_is_saved_and_served(monkeypatch):
    import os

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.db import apply_migrations, connect
    from f.dhr.O2 import kgraph
    from f.dhr.O2.app_backend import get_kgraph

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = 'kg1'")
        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews, model,"
            " settings) VALUES ('kg1', 'n', 'me', 'DHRC-100', 'pilot', 'm', '{}')"
        )
        for part, k in ((1, "k1"), (2, "k2")):
            conn.execute(
                "INSERT INTO wiki.documents (instance_id, doc_id, part, n_parts, dataset, revision,"
                " file_name, sha256, n_chars, knowledge_id) VALUES ('kg1', 'R1', %s, 2, 'DHRC-100',"
                " 'r', %s, 'h', 5, %s)",
                (part, f"R1 (part {part} of 2).md", k),
            )
        nodes = [
            {"name": "Adult A", "kg": "k1", "attributes": ["The victim"], "n_chunks": 1},
            {"name": "Police", "kg": "k2", "attributes": [], "n_chunks": 1},
            {"name": "GP", "kg": "k2", "attributes": [], "n_chunks": 1},
        ]
        relations = [{"source": "Police", "target": "GP", "kg": "k2", "type": "Referred to"}]
        assert kgraph.save_graph(conn, "kg1", nodes, relations) == {"nodes": 3, "relations": 1}
        assert kgraph.save_graph(conn, "kg1", nodes, relations)["nodes"] == 3  # replaces
    graph = get_kgraph.main("kg1")
    # An unnamed police force stays with its review and links to its type; the GP is a person.
    assert graph["total_nodes"] == 4 and not graph["truncated"]
    assert graph["nodes"][0]["id"] == "R1␟police"  # best-connected first
    assert graph["links"] == [
        {"source": "R1␟police", "target": "R1␟gp", "type": "Referred to"},
        {"source": "R1␟police", "target": "type␟police force", "type": "Is a"},
    ]
    assert graph["relation_types"] == {"Referred to": 1, "Is a": 1}
    assert get_kgraph.main("kg1", max_nodes=1)["truncated"]
    plain = get_kgraph.main("kg1", join_reviews=False)
    assert plain["total_nodes"] == 3 and plain["relation_types"] == {"Referred to": 1}


def test_the_server_gives_windmill_the_graph_password():
    from pathlib import Path

    server = (Path(__file__).parent.parent / "server/windmill.sh").read_text(encoding="utf-8")
    assert "f/dhr/weknora_graph_password" in server and "WEKNORA_GRAPH_PASSWORD" in server


def test_the_client_deletes_a_knowledge_base_once():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if len(calls) == 1:
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404, json={"success": False, "error": "not found"})

    wk = fake_weknora(handler)
    assert wk.delete_knowledge_base("kb1") is True
    assert wk.delete_knowledge_base("kb1") is False  # already gone
    assert calls[0] == ("DELETE", "/api/v1/knowledge-bases/kb1")


def test_delete_graph_removes_this_knowledge_base_in_batches():
    from f.dhr.O2 import kgraph

    seen = []
    left = [2500]

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def run(self, query):
            seen.append(query)
            n = min(1000, left[0])
            left[0] -= n
            return type("R", (), {"single": lambda self: {"n": n}})()

    class Driver:
        def session(self):
            return Session()

    assert kgraph.delete_graph("0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", driver=Driver()) == 2500
    assert len(seen) == 4 and all(
        "`ENTITY0b1c2d3e_4f50_6172_8394_a5b6c7d8e9f0`" in q and "DETACH DELETE" in q for q in seen
    )


def test_a_wiki_is_deleted_everywhere(monkeypatch):
    import os

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.db import apply_migrations, connect
    from f.dhr.O2 import kgraph
    from f.dhr.O2.delete_wiki import delete_wiki

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM wiki.instances WHERE instance_id IN ('del1', 'keep1')")
        for instance_id, owner in (("del1", "me"), ("keep1", "me")):
            conn.execute(
                "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews, model,"
                " settings, weknora_kb_id, flow_job_id) VALUES (%s, 'n', %s, 'DHRC-100', 'pilot',"
                " 'm', '{}', %s, 'job1')",
                (instance_id, owner, "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"),
            )
            conn.execute(
                "INSERT INTO wiki.documents (instance_id, doc_id, dataset, revision, file_name,"
                " sha256, n_chars, knowledge_id) VALUES (%s, 'R1', 'DHRC-100', 'r', 'R1.md', 'h',"
                " 5, 'k1')",
                (instance_id,),
            )
            kgraph.save_graph(conn, instance_id, [{"name": "A", "kg": "k1"}], [])
    monkeypatch.setenv("WM_USERNAME", "me")
    deleted = []

    released = []

    class FakeWeKnora:
        def delete_knowledge_base(self, kb_id):
            deleted.append(kb_id)
            return True

        def release_entry(self, entry_id, build):
            released.append(build)
            return True

    monkeypatch.setattr(delete_wiki, "WeKnora", FakeWeKnora)
    monkeypatch.setattr(delete_wiki, "delete_graph", lambda kb_id: 7)
    monkeypatch.setattr(delete_wiki, "stop_flow", lambda job: f"cancelled {job}")
    asked = []
    monkeypatch.setattr(
        delete_wiki,
        "stop_model",
        lambda others, model="default": asked.append(others) or "asked it to stop",
    )

    with pytest.raises(ValueError, match="both"):
        delete_wiki.main("del1", "del2")  # the confirmation must match
    monkeypatch.setenv("WM_USERNAME", "someone-else")
    monkeypatch.setattr(delete_wiki, "is_admin", lambda: False)
    with pytest.raises(ValueError, match="only they"):
        delete_wiki.main("del1", "del1")
    assert deleted == []
    # A workspace admin may delete someone else's build, but leaves their model job alone.
    monkeypatch.setattr(delete_wiki, "is_admin", lambda: True)
    result = delete_wiki.main("keep1", "keep1")
    assert released == ["keep1"]  # its owner's WeKnora entry is free again
    assert "left me's model job alone" in result["model_job"] and asked == []
    with connect(url) as conn:
        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews, model,"
            " settings) VALUES ('keep1', 'n', 'me', 'DHRC-100', 'pilot', 'm', '{}')"
        )
        conn.execute(
            "INSERT INTO wiki.documents (instance_id, doc_id, dataset, revision, file_name,"
            " sha256, n_chars, knowledge_id) VALUES ('keep1', 'R1', 'DHRC-100', 'r', 'R1.md',"
            " 'h', 5, 'k1')"
        )
    deleted.clear()

    monkeypatch.setenv("WM_USERNAME", "me")
    result = delete_wiki.main("del1", "del1")
    assert deleted == ["0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"]
    assert result["database"] == {"documents": 1, "pages": 0, "knowledge_graph_entities": 1}
    assert "7 entities" in result["graph_database"] and result["pipeline"] == "cancelled job1"
    assert result["model_job"] == "asked it to stop" and asked == [[]]  # keep1 isn't building
    with connect(url) as conn:
        for table in ("instances", "documents", "kg_nodes"):
            assert conn.execute(
                f"SELECT count(*) FROM wiki.{table} WHERE instance_id = 'del1'"
            ).fetchone() == (0,)
        # Other builds are untouched.
        assert conn.execute(
            "SELECT count(*) FROM wiki.documents WHERE instance_id = 'keep1'"
        ).fetchone() == (1,)
    with pytest.raises(ValueError, match="No wiki build"):
        delete_wiki.main("del1", "del1")


def test_the_model_job_is_tidied_up_unless_another_build_needs_it(monkeypatch):
    from f.dhr.O2.delete_wiki import delete_wiki

    stopped = []

    class FakeBlythe:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def stop_server(self, run_id):
            stopped.append(run_id)

    monkeypatch.setattr(delete_wiki, "Blythe", FakeBlythe)
    status = {"run_id": "gw-1", "slurm_job_id": "42", "job_state": "waiting"}
    monkeypatch.setattr(delete_wiki, "gateway_status", lambda model="default": status)
    assert "still use it" in delete_wiki.stop_model(["wiki-2"]) and stopped == []
    assert "SLURM job 42" in delete_wiki.stop_model([]) and stopped == ["gw-1"]
    status.update(job_state="stopped")
    assert "already ended" in delete_wiki.stop_model([])
    status.update(run_id=None)
    assert "no model job" in delete_wiki.stop_model([])
    monkeypatch.setattr(
        delete_wiki, "gateway_status", lambda model="default": {"error": "can't ask"}
    )
    assert "stops by itself" in delete_wiki.stop_model([]) and stopped == ["gw-1"]


# --- folders kept in English (f/dhr/O2/folders.py) ---------------------------------------


class FakeFolders:
    """WeKnora's folder tree and pages, as far as f/dhr/O2/folders.py uses them."""

    def __init__(self):
        self.folders, self.pages, self.n = {}, [], 0

    def add(self, name, parent=""):
        self.n += 1
        fid = f"f{self.n}"
        depth = 1 + (self.folders[parent]["depth"] if parent else 0)
        self.folders[fid] = {"id": fid, "name": name, "parent_id": parent, "depth": depth}
        return fid

    def path(self, fid):
        f = self.folders[fid]
        return (self.path(f["parent_id"]) + "/" if f["parent_id"] else "") + f["name"]

    def wiki_folders(self, kb_id, parent_id=""):
        kids = [f for f in self.folders.values() if f["parent_id"] == parent_id]
        return [
            {
                **f,
                "path": self.path(f["id"]),
                "has_children": any(g["parent_id"] == f["id"] for g in self.folders.values()),
            }
            for f in kids
        ]

    def create_wiki_folder(self, kb_id, name, parent_id=""):
        if any(f["name"] == name and f["parent_id"] == parent_id for f in self.folders.values()):
            raise RuntimeError("WeKnora answered 409: conflict")
        return {"id": self.add(name, parent_id)}

    def update_wiki_folder(self, kb_id, folder_id, *, name="", parent_id=None):
        f = self.folders[folder_id]
        target = f["parent_id"] if parent_id is None else parent_id
        new = name or f["name"]
        if any(
            g["name"] == new and g["parent_id"] == target and g["id"] != folder_id
            for g in self.folders.values()
        ):
            raise RuntimeError("WeKnora answered 409: conflict")
        f.update(name=new, parent_id=target)

    def delete_wiki_folder(self, kb_id, folder_id):
        assert not any(g["parent_id"] == folder_id for g in self.folders.values())
        assert not any(p["folder_id"] == folder_id for p in self.pages)
        del self.folders[folder_id]

    def move_wiki_page(self, kb_id, slug, folder_id):
        next(p for p in self.pages if p["slug"] == slug)["folder_id"] = folder_id

    def wiki_pages(self, kb_id):
        return [dict(p) for p in self.pages]


def test_seed_folders_makes_only_the_missing_ones():
    from f.dhr.O2.folders import SEED_FOLDERS, seed_folders

    wk = FakeFolders()
    wk.add("People")
    made = seed_folders(wk, "kb")
    assert "People" not in made and len(made) == len(SEED_FOLDERS) - 1
    assert seed_folders(wk, "kb") == []


def test_english_folders_renames_and_merges():
    import json

    from f.dhr.O2.folders import english_folders, has_chinese

    wk = FakeFolders()
    health_en = wk.add("Health & Wellbeing")
    health_zh = wk.add("健康与福祉")
    sub_zh = wk.add("物质滥用", health_zh)
    law_zh = wk.add("法律概念")
    wk.pages = [
        {"slug": "concept/alcohol", "folder_id": sub_zh},
        {"slug": "concept/wellbeing", "folder_id": health_zh},
        {"slug": "concept/abh", "folder_id": law_zh},
    ]
    english = {
        "健康与福祉": "Health & Wellbeing",
        "物质滥用": "Substance Misuse",
        "法律概念": "Legal Concepts",
    }
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        out = []
        for line in prompt.splitlines():
            if line.startswith("- id "):
                fid, rest = line[5:].split(":", 1)
                name = rest.split("→", 1)[1].split("|", 1)[0].strip()
                out.append({"id": fid, "english": english[name]})
        return json.dumps({"translations": out})

    result = english_folders(wk, "kb", ask=ask)
    assert result == {"chinese": 3, "renamed": 2, "merged": 1, "pages_moved": 1, "left": 0}
    assert "English beside it: Health & Wellbeing" in prompts[0]
    assert len(prompts) == 2  # top level, then the sub-folder
    assert not any(has_chinese(f["name"]) for f in wk.folders.values())
    assert health_zh not in wk.folders
    assert wk.folders[sub_zh]["parent_id"] == health_en
    assert wk.path(sub_zh) == "Health & Wellbeing/Substance Misuse"
    assert {p["slug"]: p["folder_id"] for p in wk.pages}["concept/wellbeing"] == health_en
    assert english_folders(wk, "kb", ask=ask)["chinese"] == 0  # nothing left, no call
    assert len(prompts) == 2


def test_english_folders_ignores_bad_answers():
    from f.dhr.O2.folders import english_folders

    wk = FakeFolders()
    wk.add("案例与人物")
    result = english_folders(
        wk, "kb", ask=lambda p: '{"translations": [{"id": "f1", "english": "案例"}]}'
    )
    assert result["renamed"] == 0 and result["left"] == 1


# --- joining entities across reviews (f/dhr/O2/entities.py) ------------------------------


def test_names_are_tidied_before_matching():
    from f.dhr.O2.entities import spell_out, tidy_name

    assert tidy_name("  The  Metropolitan Police. ") == "metropolitan police"
    assert tidy_name("Children\u2019s Services") == "children's services"
    assert tidy_name("Theo") == "theo"  # only a whole leading "the"
    assert spell_out("wiltshire csp") == "wiltshire community safety partnership"


def test_named_organisations_join_and_similar_ones_share_a_type():
    from f.dhr.O2.entities import describe, joined_key

    def key(name, attributes=None, doc="R1"):
        return describe(doc, name, attributes)

    # One national body, one node, whatever the review or spelling.
    assert key("Crown Prosecution Service") == key("CPS", doc="R2")
    assert key("Crown Prosecution Service (CPS)", doc="R3") == key("CPS", doc="R2")
    assert key("Crown Prosecution Service")[0] == "*\u241fcrown prosecution service"
    # Two local bodies of one type: two nodes, one type.
    wilts, bromley = key("Wiltshire CSP"), key("Bromley Community Safety Partnership", doc="R2")
    assert wilts[0] != bromley[0]
    assert wilts[1] == bromley[1] == "Community Safety Partnership"
    assert key("Wiltshire Community Safety Partnership", doc="R9")[0] == wilts[0]
    # An agency named only by its type stays with its review, under its type.
    assert key("the police") == ("R1\u241fpolice", "Police force")
    assert key("Police", doc="R2")[0] == "R2\u241fpolice"
    for unnamed in ("GP practice", "MARAC", "Adult Social Care", "Children's Services",
                    "Police station", "Crown Court", "Local authority",
                    "Community mental health team", "MARAC meeting", "CCG"):  # fmt: skip
        assert joined_key(unnamed) is None, unnamed
        assert key(unnamed)[1], unnamed
    assert key("Agency") == ("R1\u241fagency", None)  # an agency, but of no known type
    for named in ("Metropolitan Police Service", "Hertfordshire County Council", "Victim Support",
                  "Home Office", "Wiltshire MARAC", "Swindon Crown Court", "NHS England",
                  "Somerset CCG", "Hammersmith & Fulham CSP"):  # fmt: skip
        assert joined_key(named), named
    # People, homes, events and dates are never joined and have no type.
    for person in ("Adult A", "Child 2", "the victim", "Mary", "Mary's GP", "the victim's son",
                   "Mother", "GP", "GP at Riverside Surgery", "PC Smith", "Police officers",
                   "Home in Northtown", "Disclosure to GP", "March 2017"):  # fmt: skip
        assert key(person) == (f"R1\u241f{person.lower().removeprefix('the ')}", None), person
    # What the model says decides.
    assert key("Safe Steps", ["Kind: agency", "Type: Domestic abuse service"]) == (
        "*\u241fsafe steps",
        "Domestic abuse or victim support service",
    )
    assert key("Safe Steps", ["Kind: agency", "Type: Peer mentoring scheme"])[1] == (
        "Peer mentoring scheme"
    )
    assert key("Wiltshire Police", ["Kind: person"]) == ("R1\u241fwiltshire police", None)
    assert describe("R1", "Wiltshire Police", join_reviews=False) == (
        "R1\u241fwiltshire police",
        None,
    )


def test_the_graph_prompt_asks_for_kinds_types_and_consistent_agency_names():
    from f.dhr.O2.entities import KINDS, details, kind_of
    from f.dhr.O2.graph import EXAMPLE_NODES, INSTRUCTIONS

    for kind in KINDS:
        assert f'"Kind: {kind}"' in INSTRUCTIONS
    assert '"Type: Community Safety' in INSTRUCTIONS and "full official name" in INSTRUCTIONS
    assert all(kind_of(n["attributes"]) in KINDS for n in EXAMPLE_NODES)
    agencies = [n for n in EXAMPLE_NODES if kind_of(n["attributes"]) == "agency"]
    assert agencies and all("type" in details(n["attributes"]) for n in agencies)


def seed_two_reviews(url, iid):
    """R1: Adult A contacted Wiltshire Police and the Wiltshire CSP. R2: another Adult A
    contacted "the Wiltshire police" and Bromley Community Safety Partnership."""
    from f.dhr.db import apply_migrations, connect
    from f.dhr.O2 import kgraph

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = %s", (iid,))
        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews,"
            " model, settings) VALUES (%s, 'n', 'me', 'DHRC-100', 'pilot', 'm', '{}')",
            (iid,),
        )
        for doc, k in (("R1", "k1"), ("R2", "k2")):
            conn.execute(
                "INSERT INTO wiki.documents (instance_id, doc_id, part, n_parts, dataset, revision,"
                " file_name, sha256, n_chars, knowledge_id) VALUES (%s, %s, 1, 1, 'DHRC-100',"
                " 'r', %s, 'h', 5, %s)",
                (iid, doc, f"{doc}.md", k),
            )
        kgraph.save_graph(
            conn,
            iid,
            [
                {"name": "Adult A", "kg": "k1"},
                {"name": "Wiltshire Police", "kg": "k1"},
                {"name": "Wiltshire CSP", "kg": "k1"},
                {"name": "Adult A", "kg": "k2"},
                {"name": "the Wiltshire police", "kg": "k2"},
                {"name": "Bromley Community Safety Partnership", "kg": "k2"},
            ],
            [
                {
                    "source": "Adult A",
                    "target": "Wiltshire Police",
                    "kg": "k1",
                    "type": "Contacted",
                },
                {"source": "Adult A", "target": "Wiltshire CSP", "kg": "k1", "type": "Contacted"},
                {
                    "source": "Adult A",
                    "target": "the Wiltshire police",
                    "kg": "k2",
                    "type": "Contacted",
                },
                {
                    "source": "Adult A",
                    "target": "Bromley Community Safety Partnership",
                    "kg": "k2",
                    "type": "Contacted",
                },
            ],
        )


def test_the_knowledge_graph_tab_joins_reviews_and_groups_by_type(monkeypatch):
    import os

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.O2.app_backend import get_kgraph

    seed_two_reviews(url, "kj1")
    g = get_kgraph.main("kj1")
    by_id = {n["id"]: n for n in g["nodes"]}
    police = by_id["*\u241fwiltshire police"]
    assert police["docs"] == ["R1", "R2"] and police["doc_id"] == "Shared by 2 reviews"
    assert "R1\u241fadult a" in by_id and "R2\u241fadult a" in by_id  # two people
    csp = by_id["type\u241fcommunity safety partnership"]
    assert csp["is_type"] and csp["doc_id"] == "Type of organisation"
    is_a = {(x["source"], x["target"]) for x in g["links"] if x["type"] == "Is a"}
    assert ("*\u241fwiltshire community safety partnership", csp["id"]) in is_a
    assert ("*\u241fbromley community safety partnership", csp["id"]) in is_a
    assert g["shared_entities"] == 1 and g["organisation_types"] == 2
    apart = get_kgraph.main("kj1", join_reviews=False)
    assert len(apart["nodes"]) == 6 and "Is a" not in apart["relation_types"]
    one = get_kgraph.main("kj1", doc_id="R1")  # one review alone: nothing to join
    assert {n["doc_id"] for n in one["nodes"]} == {"R1"}


# --- graph analytics (f/dhr/O2/analysis.py) ----------------------------------------------


def test_the_analysis_graph_is_joined_like_the_tab():
    from f.dhr.O2.analysis import build_graph

    nodes = [
        ("R1", "Adult A", []),
        ("R1", "Wiltshire Police", []),
        ("R2", "the Wiltshire police", []),
        ("R2", "Adult A", []),
        ("R2", "Mary", []),
    ]
    relations = [
        ("R1", "Adult A", "Wiltshire Police", "Disclosed abuse to"),
        ("R1", "Wiltshire Police", "Adult A", "Referred to"),  # same pair, other way: weight 2
        ("R2", "Adult A", "the Wiltshire police", "Disclosed abuse to"),
        ("R2", "Mary", "Mary", "Contacted"),  # a loop: dropped
    ]
    joined = build_graph(nodes, relations, True)
    police = "*\u241fwiltshire police"
    assert joined["nodes"][police] == {
        "name": "Wiltshire Police",
        "docs": ["R1", "R2"],
        "is_type": False,
    }
    assert joined["nodes"]["type\u241fpolice force"]["is_type"]
    assert joined["edges"][(police, "R1\u241fadult a")]["weight"] == 2
    assert joined["edges"][(police, "type\u241fpolice force")]["types"] == {"Is a": 1}
    assert len(joined["nodes"]) == 5 and len(joined["edges"]) == 3
    apart = build_graph(nodes, relations, False)
    assert len(apart["nodes"]) == 5 and len(apart["edges"]) == 2


def fake_results(graph):
    """Stand-in engine output: community by first letter of the name, one component."""
    return {
        k: {
            "degree": sum(1 for e in graph["edges"] if k in e),
            "pagerank": float(len(k)),
            "betweenness": 0.0,
            "community": ord(graph["nodes"][k]["name"][0]),
            "component": 7,
            "similar": [],
        }
        for k in graph["nodes"]
    }


def test_the_summary_lists_communities_and_similar_reviews():
    from f.dhr.O2.analysis import build_graph, renumber, summarise

    everywhere = ("Wiltshire Police", "Wiltshire Council")
    nodes = [(d, n, []) for d in ("R1", "R2", "R3") for n in everywhere]
    nodes += [("R1", "Wiltshire Probation Service", []), ("R2", "Wiltshire Probation Service", [])]
    nodes += [
        ("R1", "Avon Hospital", []),
        ("R3", "Swindon Hospital", []),
        ("R4", "Kent Police", []),
    ]
    relations = [
        ("R1", "Wiltshire Police", "Wiltshire Council", "Referred to"),
        ("R1", "Wiltshire Probation Service", "Avon Hospital", "Contacted"),
    ]
    graph = build_graph(nodes, relations, True)
    results = fake_results(graph)
    renumber(results, "community")
    renumber(results, "component")
    assert {r["component"] for r in results.values()} == {1}
    summary = summarise(graph, results, True)
    assert summary["reviews"] == 4 and summary["organisation_types"] == 4
    assert summary["shared_entities"] == 3  # Wiltshire Police, Council and Probation Service
    # The police and council are in most reviews, and types never count, so R1 and R2 are
    # alike through the probation service alone.
    pairs = summary["similar_reviews"]
    assert (pairs[0]["a"], pairs[0]["b"], pairs[0]["examples"]) == (
        "R1",
        "R2",
        ["Wiltshire Probation Service"],
    )
    assert all("Police force" not in p["examples"] for p in pairs)
    top = summary["top_communities"][0]
    assert top["size"] >= 2 and all(name not in ("Police force",) for name in top["top"])


def test_an_analysis_run_is_guarded_saved_and_served(monkeypatch):
    import os

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.db import connect
    from f.dhr.O2 import analysis
    from f.dhr.O2.app_backend import get_analysis
    from f.dhr.O2.run_analysis import run_analysis

    seed_two_reviews(url, "an1")
    with connect(url) as conn:
        conn.execute("DELETE FROM wiki.kg_analysis_runs")
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = 'an2'")
        conn.execute(
            "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews,"
            " model, settings) VALUES ('an2', 'n', 'me', 'DHRC-100', 'pilot', 'm', '{}')"
        )

    monkeypatch.setattr(analysis, "run_networkx", fake_results)
    with pytest.raises(ValueError, match="no knowledge graph"):
        run_analysis.main("an2")
    with pytest.raises(ValueError, match="engine"):
        run_analysis.main("an1", engine="spark")
    result = run_analysis.main("an1", engine="networkx")
    # 2 people, Wiltshire Police (joined), 2 CSPs, and 2 types; 4 contacts and 3 "Is a".
    assert result["engine"] == "networkx" and result["nodes"] == 7 and result["links"] == 7
    with pytest.raises(run_analysis.Busy, match="less than a minute"):
        run_analysis.main("an1", engine="networkx")

    served = get_analysis.main("an1")
    assert served["has_graph"] and served["busy_with"] is None
    assert served["runs"][0]["status"] == "done" and served["runs"][0]["nodes"] == 7
    names = {n["name"]: n for n in served["result"]["nodes"]}
    assert names["Wiltshire Police"]["docs"] == ["R1", "R2"]
    assert names["Community Safety Partnership"]["is_type"]
    assert not names["Wiltshire Police"]["is_type"]

    with connect(url) as conn:
        # Another run in progress blocks every build; a stuck one is cleared.
        conn.execute(
            "INSERT INTO wiki.kg_analysis_runs (instance_id, status, started_at)"
            " VALUES ('an2', 'running', now())"
        )
        with pytest.raises(run_analysis.Busy, match="Another analysis"):
            run_analysis.start_run(conn, "an1", {})
        conn.execute(
            "UPDATE wiki.kg_analysis_runs SET started_at = now() - interval '20 minutes'"
            " WHERE status = 'running'"
        )
        conn.execute(
            "UPDATE wiki.kg_analysis_runs SET started_at = now() - interval '5 minutes'"
            " WHERE instance_id = 'an1'"
        )
        new_id = run_analysis.start_run(conn, "an1", {})
        assert (
            conn.execute(
                "SELECT status FROM wiki.kg_analysis_runs WHERE instance_id = 'an2'"
            ).fetchone()[0]
            == "failed"
        )

        # A failed engine marks the run failed; only the last few runs are kept.
        def broken(graph):
            raise RuntimeError("boom")

        monkeypatch.setattr(analysis, "run_networkx", broken)
        with pytest.raises(RuntimeError, match="boom"):
            analysis.analyse(conn, new_id, "an1", "networkx", True)
        assert conn.execute(
            "SELECT status, error FROM wiki.kg_analysis_runs WHERE run_id = %s", (new_id,)
        ).fetchone() == ("failed", "boom")
        monkeypatch.setattr(analysis, "run_networkx", fake_results)
        for _ in range(7):
            rid = conn.execute(
                "INSERT INTO wiki.kg_analysis_runs (instance_id) VALUES ('an1') RETURNING run_id"
            ).fetchone()[0]
            analysis.analyse(conn, rid, "an1", "networkx", True)
        kept = conn.execute(
            "SELECT count(*) FROM wiki.kg_analysis_runs WHERE instance_id = 'an1'"
        ).fetchone()[0]
        assert kept == analysis.KEEP_RUNS
        # Deleting the build removes its analyses.
        conn.execute("DELETE FROM wiki.instances WHERE instance_id = 'an1'")
        assert not conn.execute(
            "SELECT count(*) FROM wiki.kg_analysis_runs WHERE instance_id = 'an1'"
        ).fetchone()[0]


def test_networkx_gives_every_measure():
    pytest.importorskip("networkx")
    from f.dhr.O2.analysis import build_graph, run_networkx

    nodes = [("R1", n, []) for n in ("A", "B", "C", "D", "E")]
    relations = [
        ("R1", "A", "B", "x"),
        ("R1", "B", "C", "x"),
        ("R1", "C", "A", "x"),
        ("R1", "C", "D", "x"),
    ]
    out = run_networkx(build_graph(nodes, relations, True))
    c, a = out["R1\u241fc"], out["R1\u241fa"]
    assert c["degree"] == 3 and c["betweenness"] > a["betweenness"]
    assert out["R1\u241fe"]["component"] != a["component"]
    # Similarity is the share of linked entities two have in common (Jaccard): A links to
    # {B, C}, D to {C} (1 of 2), B to {A, C} (1 of 3), C to {A, B, D} (1 of 4).
    # (Fix 25 Nov 2026: this test expected B first; it never ran locally, without networkx.)
    assert [(k, round(s, 2)) for k, s in a["similar"]] == [
        ("R1\u241fd", 0.5),
        ("R1\u241fb", 0.33),
        ("R1\u241fc", 0.25),
    ]


def test_roles_and_documents_are_not_joined_as_organisations():
    from f.dhr.O2.entities import joined_key

    for name in (
        "Chair of the Community Safety Partnership",
        "NPS IMR",
        "Manager at Refuge",
        "Multi-agency Statutory Guidance for the Conduct of Domestic Homicide Reviews",
    ):
        assert joined_key(name) is None, name
    assert joined_key("Ministry of Justice") == "ministry of justice"
    assert joined_key("Magistrates' Court") is None
    assert joined_key("Mental health professionals") is None


# --- one WeKnora entry per person per gateway model (26 Nov 2026) -------------------------

BF16 = {
    "id": "qwen-27b-bf16",
    "label": "Qwen3.8 27B BF16",
    "model": "Qwen/Qwen3.8-27B",
    "context_window": 131072,
    "concurrency": 64,
}


class FakeModels:
    """WeKnora's model list, copy and update, as far as WeKnora.model_entry uses them."""

    def __init__(self, models):
        self.models, self.calls, self.keys = models, [], {}

    def __call__(self, request):
        self.calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"success": True, "data": self.models})
        if request.method == "GET":
            found = [m for m in self.models if m["id"] == request.url.path.split("/")[-1]]
            if not found:
                return httpx.Response(404, json={"success": False})
            return httpx.Response(200, json={"success": True, "data": found[0]})
        body = json.loads(request.content)
        if request.url.path.endswith("/credentials"):
            self.keys[request.url.path.split("/")[-2]] = body["api_key"]
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and request.url.path.endswith("/models"):
            made = {**body, "id": f"m{len(self.models) + 1}"}
            self.keys[made["id"]] = made["parameters"].pop("api_key")  # never shown back
            self.models.append(made)
            return httpx.Response(201, json={"success": True, "data": made})
        if request.url.path.endswith("/copy"):
            source = next(m for m in self.models if request.url.path.split("/")[-2] == m["id"])
            copy = {**source, "id": f"m{len(self.models) + 1}", **body}
            self.models.append(copy)
            return httpx.Response(201, json={"success": True, "data": copy})
        entry = next(m for m in self.models if m["id"] == request.url.path.split("/")[-1])
        entry.update(body)
        return httpx.Response(200, json={"success": True, "data": entry})


BF16_GRAPHS = {**BF16, "id": "qwen-27b-bf16-graphs", "label": "Qwen3.8 27B BF16 graphs"}


def test_one_entry_per_person_is_reused_for_every_model_never_copied():
    """29 Nov 2026 (problem "duplicate WeKnora model entries"): each new model choice used to
    copy another entry. Now "Qwen (<you>)" is switched to the chosen model instead."""
    hand_made = {
        "id": "m1",
        "name": "default",
        "display_name": "Qwen (rshields2004)",
        "type": "KnowledgeQA",
        "source": "remote",
        "description": "made by hand",
        "parameters": {"base_url": "http://llm-gateway:8000/v1"},
    }
    someone_elses = {**hand_made, "id": "m9", "display_name": "Qwen (markcoding05)"}
    fake = FakeModels([someone_elses, hand_made])
    wk = fake_weknora(fake, shared=True)

    entry = wk.model_entry(BF16, user="rshields2004")
    assert entry["id"] == "m1" and entry["name"] == "qwen-27b-bf16"
    assert entry["display_name"] == "Qwen (rshields2004)"
    assert entry["parameters"]["context_window"] == 131072
    assert entry["parameters"]["max_concurrency"] == 64
    assert "Qwen/Qwen3.8-27B through the NarraTrace LLM gateway" in entry["description"]
    assert not any(path.endswith("/copy") for _, path in fake.calls)
    assert someone_elses["name"] == "default"  # never touched

    fake.calls.clear()
    assert wk.model_entry(BF16, user="rshields2004")["id"] == "m1"
    # already right: nothing changed but the key, set again at every build
    assert fake.calls == [("GET", "/api/v1/models"), ("PUT", "/api/v1/models/m1/credentials")]

    assert wk.model_entry(BF16_GRAPHS, user="rshields2004")["id"] == "m1"
    assert hand_made["name"] == "qwen-27b-bf16-graphs"
    assert len(fake.models) == 2  # still one entry each: no duplicates


def test_older_copies_are_left_alone_and_their_own_entry_chosen():
    """Entries the pipeline copied before 29 Nov stay (older wikis use them)."""
    own = {
        "id": "m1",
        "name": "default",
        "display_name": "Qwen (rshields2004)",
        "type": "KnowledgeQA",
        "created_at": "2026-11-26T17:42:37Z",
        "parameters": {"base_url": "http://llm-gateway:8000/v1"},
    }
    old_copy = {
        **own,
        "id": "m2",
        "name": "qwen-27b-bf16",
        "display_name": "Qwen3.8 27B BF16 (rshields2004)",
        "created_at": "2026-11-26T17:43:39Z",
        "parameters": {**own["parameters"], "context_window": 131072, "max_concurrency": 64},
    }
    fake = FakeModels([old_copy, own])
    entry = fake_weknora(fake, shared=True).model_entry(BF16, user="rshields2004")
    assert entry["id"] == "m1"  # their "Qwen (...)", even though m2 already matches
    assert old_copy["name"] == "qwen-27b-bf16" and len(fake.models) == 2


def test_someone_with_only_an_older_copy_has_it_renamed_not_copied():
    old_copy = {
        "id": "m4",
        "name": "qwen-27b-bf16",
        "display_name": "Qwen3.8 27B BF16 (ks0610)",
        "type": "KnowledgeQA",
        "parameters": {"base_url": "http://llm-gateway:8000/v1"},
    }
    fake = FakeModels([old_copy])
    entry = fake_weknora(fake, shared=True).model_entry(BF16_GRAPHS, user="ks0610")
    assert entry["id"] == "m4" and entry["display_name"] == "Qwen (ks0610)"
    assert entry["name"] == "qwen-27b-bf16-graphs" and len(fake.models) == 1


def test_a_build_is_stamped_on_the_entry_and_taken_off_when_it_ends():
    """29 Nov 2026: WeKnora sends the entry's custom headers with every call, so the gateway
    can record which build each call was for."""
    mine = {
        "id": "m1",
        "name": "qwen-27b-bf16",
        "display_name": "Qwen (rshields2004)",
        "type": "KnowledgeQA",
        "parameters": {
            "context_window": 131072,
            "max_concurrency": 64,
            "custom_headers": {"X-Other": "kept"},
        },
    }
    fake = FakeModels([mine])
    wk = fake_weknora(fake, shared=True)
    entry = wk.model_entry(BF16, user="rshields2004", build="wiki-1", in_use=lambda i: {})
    headers = entry["parameters"]["custom_headers"]
    assert headers == {"X-Other": "kept", "X-NarraTrace-Build": "wiki-1"}
    # check_setup (no build yet) leaves the stamp alone; a newer build replaces it.
    assert wk.model_entry(BF16, user="rshields2004")["parameters"]["custom_headers"] == headers
    wk.model_entry(BF16_GRAPHS, user="rshields2004", build="wiki-2", in_use=lambda i: {})
    assert mine["parameters"]["custom_headers"]["X-NarraTrace-Build"] == "wiki-2"
    assert mine["name"] == "qwen-27b-bf16-graphs" and len(fake.models) == 1

    assert wk.release_entry("m1", "wiki-1") is False  # not its stamp any more
    assert mine["parameters"]["custom_headers"]["X-NarraTrace-Build"] == "wiki-2"
    assert wk.release_entry("m1", "wiki-2") is True
    assert mine["parameters"]["custom_headers"] == {"X-Other": "kept"}
    assert mine["name"] == "qwen-27b-bf16-graphs"  # nothing else changed
    assert wk.release_entry("m1", "wiki-2") is False
    assert wk.release_entry("gone", "wiki-2") is False
    assert wk.release_entry(None, "wiki-2") is False


def test_one_build_at_a_time_per_person():
    mine = {
        "id": "m1",
        "name": "qwen-27b-bf16",
        "display_name": "Qwen (rshields2004)",
        "type": "KnowledgeQA",
        "parameters": {"context_window": 131072, "max_concurrency": 64},
    }
    fake = FakeModels([mine])
    wk = fake_weknora(fake, shared=True)
    running = {"m1": {"wiki-1": "qwen-27b-bf16"}}
    for model in (BF16, BF16_GRAPHS):  # the same model too: calls would be mixed up
        with pytest.raises(WeKnoraError, match=r"still running: wiki-1 \(qwen-27b-bf16\)"):
            wk.model_entry(model, user="rshields2004", build="wiki-2", in_use=running.get)
    assert mine["name"] == "qwen-27b-bf16" and "custom_headers" not in mine["parameters"]
    # The build itself (create_wiki runs after its row exists... or is retried) is fine.
    entry = wk.model_entry(BF16, user="rshields2004", build="wiki-1", in_use=running.get)
    assert entry["parameters"]["custom_headers"] == {"X-NarraTrace-Build": "wiki-1"}


CLAUDE_OPUS = {
    "id": "claude-opus-5-5",
    "label": "Claude Opus 5.5 (API)",
    "model": "claude-opus-5-5",
    "context_window": 1_000_000,
    "concurrency": 16,
    "provider": "claude",
}


def test_a_claude_build_runs_beside_a_qwen_build():
    """19 Dec 2026 (Rowan: refusing it was "silly"): each Claude model has an entry of its own,
    so a Claude build starts while a Qwen build of the same person is running, and neither
    build's entry (or its build stamp) is touched by the other."""
    qwen = {
        "id": "m1",
        "name": "qwen-27b-bf16-graphs",
        "display_name": "Qwen (rshields2004)",
        "type": "KnowledgeQA",
        "parameters": {
            "base_url": "http://llm-gateway:8000/v1",
            "context_window": 131072,
            "max_concurrency": 64,
            "custom_headers": {"X-NarraTrace-Build": "wiki-1"},
        },
    }
    fake = FakeModels([qwen])
    wk = fake_weknora(fake, shared=True)
    running = {"m1": {"wiki-1": "qwen-27b-bf16-graphs"}}
    entry = wk.model_entry(
        CLAUDE_OPUS,
        user="rshields2004",
        build="wiki-2",
        in_use=lambda i: running.get(i, {}),
        new_key=lambda: "ntk_rs_abc",
    )
    assert entry["id"] != "m1" and entry["display_name"] == "Claude Opus 5.5 (rshields2004)"
    assert entry["name"] == "claude-opus-5-5"
    assert entry["parameters"]["custom_headers"] == {"X-NarraTrace-Build": "wiki-2"}
    assert "Anthropic's API" in entry["description"]
    assert qwen["name"] == "qwen-27b-bf16-graphs"
    assert qwen["parameters"]["custom_headers"] == {"X-NarraTrace-Build": "wiki-1"}
    # Its next Claude build reuses that entry; a Qwen build never takes it over.
    claude_id = entry["id"]
    running = {"m1": {}, claude_id: {}}
    assert wk.model_entry(CLAUDE_OPUS, user="rshields2004", in_use=running.get)["id"] == claude_id
    assert wk.model_entry(BF16_GRAPHS, user="rshields2004", in_use=running.get)["id"] == "m1"
    assert len(fake.models) == 2
    # Two builds on the same Claude model still wait for each other.
    running = {claude_id: {"wiki-2": "claude-opus-5-5"}}
    with pytest.raises(WeKnoraError, match="still running: wiki-2"):
        wk.model_entry(
            CLAUDE_OPUS, user="rshields2004", build="wiki-3", in_use=lambda i: running.get(i, {})
        )


def test_with_no_entry_at_all_one_is_made_with_the_gateway_key():
    """1 Dec 2026: nobody sets WeKnora up. The entry is made with the runner's gateway key,
    not a Windmill token (which a Windmill job can't make)."""
    fake = FakeModels([])
    wk = fake_weknora(fake, shared=True)
    entry = wk.model_entry(BF16, user="ks0610", new_key=lambda: "ntk_ks0610_abc")
    assert entry["name"] == "qwen-27b-bf16" and entry["display_name"] == "Qwen (ks0610)"
    assert entry["parameters"] == {
        "base_url": "http://llm-gateway:8000/v1",
        "provider": "generic",
        "context_window": 131072,
        "max_concurrency": 64,
    }
    assert fake.keys[entry["id"]] == "ntk_ks0610_abc"
    assert "valid until" not in entry["description"]

    # Every build sets the key again (so an entry still holding an old Windmill token is
    # switched over) and makes nothing new.
    fake.keys[entry["id"]] = "an old Windmill token"
    switched = wk.model_entry(BF16_GRAPHS, user="ks0610", new_key=lambda: "ntk_ks0610_abc")
    assert switched["id"] == entry["id"] and len(fake.models) == 1
    assert fake.keys[entry["id"]] == "ntk_ks0610_abc"

    def no_key():
        raise RuntimeError("ks0610 has no Blythe account set up in Windmill")

    with pytest.raises(WeKnoraError, match="blythe_check"):
        wk.model_entry(BF16, user="someone_new", new_key=no_key)
    assert len(fake.models) == 1  # nothing made without a key

    made = wk.model_entry(BF16, user="newcomer", new_key=lambda: "ntk_n_x", build="w9")
    assert made["parameters"]["custom_headers"] == {"X-NarraTrace-Build": "w9"}


def test_making_an_entry_is_never_retried():
    """A retried POST /models after a lost answer could make a second entry."""
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "data": []})
        return httpx.Response(502, text="bad gateway")

    wk = fake_weknora(handler, shared=True)
    with pytest.raises(WeKnoraError, match="502"):
        wk.model_entry(BF16, user="ks0610", new_key=lambda: "ntk_ks0610_abc")
    assert calls.count("POST") == 1


def test_a_models_entry_follows_the_gateways_numbers():
    made = {
        "id": "m2",
        "name": "qwen-27b-bf16",
        "display_name": "Qwen (rshields2004)",
        "type": "KnowledgeQA",
        "parameters": {"context_window": 65536, "max_concurrency": 32},
    }
    fake = FakeModels([made])
    entry = fake_weknora(fake, shared=True).model_entry(BF16, user="rshields2004")
    assert ("PUT", "/api/v1/models/m2") in fake.calls and entry["id"] == "m2"
    assert made["parameters"] == {"context_window": 131072, "max_concurrency": 64}


def test_the_key_comes_from_the_gateway(monkeypatch):
    """The runner's gateway key is asked for with their own Windmill token (POST /keys)."""
    from f.dhr import llm

    asked = []
    monkeypatch.setattr(
        llm,
        "_gateway",
        lambda method, path, params=None: (
            asked.append((method, path))
            or {
                "user": "ks0610",
                "key": "ntk_ks0610_abc",
            }
        ),
    )
    assert llm.gateway_key() == "ntk_ks0610_abc" and asked == [("post", "/keys")]


def test_each_builds_model_calls_are_kept_against_a_real_database(monkeypatch):
    """29 Nov 2026: the model call history of each wiki build (needs DHR_TEST_DATABASE_URL)."""
    import os
    from datetime import datetime, timezone

    url = os.environ.get("DHR_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set DHR_TEST_DATABASE_URL to an empty test database to run this")
    os.environ["DHR_DATABASE_URL"] = url
    from f.dhr.db import apply_migrations, connect
    from f.dhr.O2 import wiki_store
    from f.dhr.O2.model_calls import model_calls

    def at(hour):
        return datetime(2026, 11, 26, hour, tzinfo=timezone.utc)

    with connect(url) as conn:
        for schema in ("corpus", "evaluation", "scratch"):
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        apply_migrations(conn)
        conn.execute("DELETE FROM wiki.instances WHERE instance_id LIKE 'mc-%'")
        for instance_id, status, start, end, entry in (
            ("mc-old", "built", at(10), at(12), "e-old"),
            ("mc-twin", "built", at(11), at(13), "e-old"),  # overlaps mc-old
            ("mc-new", "building", at(20), None, "e1"),
        ):
            conn.execute(
                "INSERT INTO wiki.instances (instance_id, name, created_by, dataset, reviews,"
                " model, settings, status, created_at, finished_at) VALUES (%s, 'n', 'me',"
                " 'DHRC-100', 'pilot', 'qwen-27b-bf16', %s, %s, %s, %s)",
                (instance_id, json.dumps({"weknora_model_id": entry}), status, start, end),
            )
        # One build at a time: mc-new is still running through entry e1.
        assert wiki_store.builds_in_use(conn, "me", "e1") == {"mc-new": "qwen-27b-bf16"}
        assert wiki_store.builds_in_use(conn, "me", "e-old") == {}
        assert wiki_store.builds_in_use(conn, "someone", "e1") == {}

        new_calls = [
            {
                "id": "c1",
                "at": at(20).timestamp() + 60,
                "model": "qwen-27b-bf16",
                "purpose": "page_write",
                "status": "ok",
                "seconds": 4.5,
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "run_id": "gw-1",
                "build": "mc-new",
            },
            {
                "id": "c2",
                "at": at(20).timestamp() + 90,
                "model": "qwen-27b-bf16",
                "purpose": "folders",
                "status": "timeout",
                "error": "no answer in time",
                "seconds": 3600,
                "build": "mc-new",
            },
        ]
        assert wiki_store.save_calls(conn, "mc-new", new_calls) == 2
        assert wiki_store.save_calls(conn, "mc-new", new_calls) == 0  # already there
        summary = wiki_store.calls_summary(conn, "mc-new")
        assert summary["calls"] == 2 and summary["failed"] == 1
        assert summary["prompt_tokens"] == 1000 and summary["completion_tokens"] == 200
        assert {s["purpose"] for s in summary["steps"]} == {"page_write", "folders"}
        assert summary["first"].startswith("2026-11-26T20:01")

    # The O2 app: counts in the build list, and the calls (failures in a few words only).
    from f.dhr.O2.app_backend import get_model_calls, get_wikis

    shown = get_model_calls.main("mc-new")
    assert shown["calls"] == 2 and shown["matched"] == ["tag"] and shown["shown"] == 2
    newest, oldest = shown["latest"]
    assert newest["status"] == "timeout" and "GPU" in newest["failure"]
    assert oldest["purpose"] == "page_write" and oldest["failure"] is None
    assert "error" not in newest  # the full error stays in the database
    listed = {b["instance_id"]: b for b in get_wikis.main()["builds"]}
    assert (listed["mc-new"]["n_calls"], listed["mc-new"]["n_failed_calls"]) == (2, 1)
    assert get_model_calls.failure("error", "prompt too long (99999 tokens)").startswith("prompt")
    assert get_model_calls.failure("error", "Blythe: /home/u/x failed") == (
        "the model job on Blythe failed"
    )

    # An older build: no tagged calls, so they are matched by person, model and time.
    monkeypatch.setenv("WM_USERNAME", "me")
    asked = []

    def gateway_calls(build=None, model=None, since=None, until=None):
        asked.append({"build": build, "model": model, "since": since, "until": until})
        if build:
            return []
        old = [
            {
                "id": "u1",
                "at": at(10).timestamp() + 5,
                "model": "qwen-27b-bf16",
                "build": None,
                "purpose": "unknown",
                "status": "ok",
                "prompt_tokens": 50,
                "completion_tokens": 5,
            },
            {
                "id": "u2",
                "at": at(11).timestamp(),
                "model": "qwen-27b-bf16",
                "build": "other",
                "purpose": "unknown",
                "status": "ok",
            },  # tagged for another build: not this one
        ]
        return [c for c in old if since <= c["at"] <= until]

    monkeypatch.setattr(model_calls, "llm_calls", gateway_calls)
    result = model_calls.main("mc-old")
    assert result["matched"] == "time-shared" and result["shared_with"] == ["mc-twin"]
    assert result["calls"] == 1 and result["new"] == 1
    assert asked[1]["model"] == "qwen-27b-bf16"
    assert asked[1]["since"] == at(10).timestamp() and asked[1]["until"] == at(12).timestamp()
    with connect(url) as conn:
        (matched,) = conn.execute(
            "SELECT matched FROM wiki.model_calls WHERE instance_id = 'mc-old'"
        ).fetchone()
    assert matched == "time-shared"
    assert model_calls.main("mc-old")["new"] == 0  # safe to run again

    monkeypatch.setenv("WM_USERNAME", "someone-else")
    with pytest.raises(ValueError, match="only they"):
        model_calls.main("mc-old")
    with connect(url) as conn:  # leave no running build behind for the other tests
        conn.execute("DELETE FROM wiki.instances WHERE instance_id LIKE 'mc-%'")
