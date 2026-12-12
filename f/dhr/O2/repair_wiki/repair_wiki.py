# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "httpx==0.28.1",
#     "psycopg[binary]==3.3.9",
#     "wmill==1.875.0",
# ]
# ///
"""O2: finish a wiki build that was counted as built with work missing (step 1 of f/dhr/O2/repair).

Fix (4 Dec 2026, Rowan: "calls simply can not be ignored if they were attempted"). Problem:
builds finished before then could be marked built although WeKnora had dropped work while the
model waited for a GPU (the DHRC-100 build: 31 of 100 reviews with no wiki page, only 33
summary pages, knowledge-graph chunks missing). Why: WeKnora gave up after a few retries and
still counted the reviews done; the pipeline believed it. Solution: new builds check before
they finish (f/dhr/O2/check_wiki, f/dhr/O2/completeness.py). This repairs an older build in
place, without building it again: it finds the reviews missing work (WeKnora failed them, no
summary page, or work WeKnora gave up on), runs each again in WeKnora, and sets the build
back to "building". The flow f/dhr/O2/repair then checks it every few minutes like a new
build (running a review again if it is still missing work) until nothing is missing, and
copies it into the analysis graph again.

Only the build's creator may repair it: the re-runs call the model through their own WeKnora
entry, which is switched to the build's model and stamped with the build, so the calls are
recorded against it (f/dhr/weknora.py model_entry). Like a new build, it waits while another
build of theirs is running (one at a time). A build with nothing missing is left as it is.
"""

from __future__ import annotations

from ...db import apply_migrations, connect
from ...llm import model_info
from ...weknora import WeKnora
from ..completeness import describe, settle
from ..wiki_store import builds_in_use, entry_lock, get_instance, release_build, runner, set_status


def main(instance_id: str, max_reruns: int = 3):
    """instance_id: the build, as the O2 app shows it (wiki-...). max_reruns: times one review
    may be run again before the build fails instead (counting earlier re-runs)."""
    wk = WeKnora()
    with connect() as conn:
        apply_migrations(conn)
        build = get_instance(conn, instance_id)
        if build["created_by"] != runner():
            raise ValueError(
                f"{instance_id} was made by {build['created_by']}: only they can repair it"
                " (the re-runs call the model through their own WeKnora entry)."
            )
        if build["status"] not in ("built", "failed"):
            raise ValueError(
                f"{instance_id} is {build['status']}: its own flow is still checking it and"
                " runs any review that is missing work again before it finishes."
            )
        if not build["kb_id"]:
            raise ValueError(f"{instance_id} has no WeKnora knowledge base: build it again.")
        # The entry the knowledge base calls the model through: switched to this build's model
        # and stamped with it, unless another build of theirs is running (one at a time).
        with conn.transaction():
            entry_lock(conn, runner())
            entry = wk.model_entry(
                model_info(build["model"]),
                user=runner(),
                in_use=lambda entry_id: builds_in_use(conn, runner(), entry_id),
                build=instance_id,
            )
            set_status(conn, instance_id, "building", "Repairing: finding the missing work")
        settled = settle(conn, wk, instance_id, build["kb_id"], max_reruns)
        if settled["complete"]:
            set_status(conn, instance_id, "built", None, finished=True)
            release_build(wk, build)
            print("Nothing is missing: the build is left as it was.", flush=True)
            return {"instance_id": instance_id, "nothing_to_do": True, **settled}
        if "rerun" in settled:
            again = settled["rerun"]
            note = f"Running {len(again)} review(s) again (round {settled['round']}): {describe(again, 3)}"
            set_status(conn, instance_id, "building", note)
            print(f"{note}\n\nAll of them: {describe(again, len(again))}", flush=True)
            return {
                "instance_id": instance_id,
                "nothing_to_do": False,
                "model": build["model"],
                "entry": entry.get("id"),
                "round": settled["round"],
                "rerun": [r["doc_id"] for r in again],
                "reasons": {r["doc_id"]: r["reasons"] for r in again},
                "dead_letters_checked": settled["dead_letters_checked"],
            }
        stuck = settled["gave_up"]
        note = f"{len(stuck)} review(s) still missing work after {max_reruns} re-run(s): {describe(stuck)}"
        set_status(conn, instance_id, "failed", note[:2000], finished=True)
        release_build(wk, build)
        raise RuntimeError(
            f"{note}. Raise max_reruns to try again, or look at why in WeKnora's logs."
        )
