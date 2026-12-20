# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "httpx==0.28.1",
#     "openai==3.51.0",
#     "psycopg[binary]==3.3.9",
#     "wmill==1.875.0",
# ]
# ///
"""O2 stage 4b: the final link pass. Every page of a finished wiki linked into the rest of it.

Rowan, 20 Dec 2026: "a final pass at the end that checks the wiki to ensure no missing
links". f/dhr/O2/links.py says how: first page names (no model), then the build's own model
for any page still without a link to it or from it, with its review's summary page as the
fall-back. Only links are added; WeKnora refreshes both pages' link lists, and a page edited
meanwhile is never overwritten (version check; the pass is applied again to the newer text).
Then the saved copy of the wiki (wiki.pages, wiki.links) is refreshed, so the O2 app and
the Neo4j copy (to_neo4j, the next step) have the new links.

The pipeline and the repair flow run it once WeKnora has finished. Run it by hand on any
build, any time (it is safe to run again: a second run adds only what is still missing).
instance_id: the build. use_model: off for names and review summaries only (no model calls).
The model is used only by the build's creator (their account runs it), and only if it is
answering already (a Claude model always is; a Qwen job on Blythe must still be up), so this
never starts a GPU job or waits for one.
"""

from __future__ import annotations

from ...db import apply_migrations, connect
from ...llm import client, gateway_status
from ...weknora import WeKnora, WeKnoraError
from ..folders import model_is_up
from ..links import SCHEMA, plan, redo
from ..wiki_store import get_instance, runner, save_wiki


def ask_model(model: str, build: str):
    llm = client(
        timeout=300,
        max_retries=1,
        default_headers={"X-NarraTrace-Purpose": "link_pass", "X-NarraTrace-Build": build},
    )

    def ask(prompt: str) -> str:
        reply = llm.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1000,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "related_pages", "schema": SCHEMA},
            },
        )
        return reply.choices[0].message.content or ""

    return ask


def main(instance_id: str, use_model: bool = True, workers: int = 8):
    wk = WeKnora()
    with connect() as conn:
        apply_migrations(conn)
        build = get_instance(conn, instance_id)
    kb_id, model = build["kb_id"], build["model"] or "default"
    if not kb_id:
        raise ValueError(f"{instance_id} has no WeKnora knowledge base")

    ask, why_not = None, None
    if not use_model:
        why_not = "use_model is off"
    elif build["created_by"] != runner():
        why_not = f"only {build['created_by']} (who made the build) can use its model"
    elif not model_is_up(gateway_status(model)):
        why_not = f"its model {model} isn't running (run this again while it is)"
    else:
        ask = ask_model(model, instance_id)
    if why_not:
        print(
            f"Not asking the model: {why_not}. Pages still unlinked get their review's"
            " summary page instead.",
            flush=True,
        )

    pages = wk.wiki_pages(kb_id)
    print(f"{len(pages):,} pages", flush=True)
    found = plan(pages, ask=ask, workers=workers, log=lambda m: print(m, flush=True))
    by_slug = {p["slug"]: p for p in pages}
    written, conflicts, failed = 0, 0, []
    for slug, content in found["contents"].items():
        try:
            wk.update_wiki_page(kb_id, slug, content, by_slug[slug].get("version"))
            written += 1
        except WeKnoraError as error:
            if "answered 409" not in str(error):
                failed.append(f"{slug}: {error}")
                continue
            conflicts += 1  # edited meanwhile: apply the pass to the newer text
            try:
                fresh = wk.wiki_page(kb_id, slug)
                again = redo(fresh, found["refs"], found["related"].get(slug, []))
                if again != (fresh.get("content") or ""):
                    wk.update_wiki_page(kb_id, slug, again, fresh.get("version"))
                written += 1
            except WeKnoraError as error2:
                failed.append(f"{slug}: {error2}")
    print(
        f"Updated {written:,} page(s) ({conflicts} edited meanwhile, redone); {len(failed)} failed",
        flush=True,
    )
    for line in failed[:20]:
        print(f"  {line}", flush=True)

    # Refresh the saved copy, so the O2 app and the Neo4j copy see the new links.
    pages = wk.wiki_pages(kb_id)
    with connect() as conn:
        stats = (
            conn.execute(
                "SELECT stats FROM wiki.instances WHERE instance_id = %s", (instance_id,)
            ).fetchone()[0]
            or {}
        )
        saved = save_wiki(conn, instance_id, pages, {**stats, **(wk.wiki_stats(kb_id) or {})})
    return {
        "instance_id": instance_id,
        "pages": len(pages),
        "links_by_name": found["by_name"],
        "pages_linked_by_model": found["by_model"],
        "pages_linked_to_their_summary": found["by_fallback"],
        "model": model if ask else None,
        "model_not_used_because": why_not,
        "pages_updated": written,
        "failed": failed,
        "still_missing_a_link": found["still_missing"],
        "saved": saved,
    }
