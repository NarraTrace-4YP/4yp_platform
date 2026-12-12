# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "neo4j==5.28.8",
#     "psycopg[binary]==3.3.9",
#     "wmill==1.875.0",
# ]
# ///
"""O2 stage 5: copy wiki builds into the analysis graph database (Neo4j, neo4j.<domain>)

Rowan, 1 Dec 2026. f/dhr/O2/neo4j_copy.py says what goes in and how. Copying a build again
replaces its previous copy, so this is always safe to rerun. The O2 pipeline runs it as its
last step for the build it made; run it by hand to copy builds made before that, or again
after a build's saved copy changes.

instance_id: the build to copy (any status). all_builds: copy every finished build instead
(status "built"), one after another; instance_id is then ignored. remove: take the build's
copy out of Neo4j instead of copying it (the build itself is untouched).

It only reads the project database and writes its own nodes (Build, Review, Entity, Page) to
the project's Neo4j (weknora-neo4j): it never touches WeKnora's nodes, Blythe or the model.
"""

from __future__ import annotations

from ...db import apply_migrations, connect
from ..neo4j_copy import copy_build, open_driver, remove_build


def main(instance_id: str = "", all_builds: bool = False, remove: bool = False):
    if not all_builds and not instance_id:
        raise ValueError("Give an instance_id, or tick all_builds")
    driver = open_driver()
    try:
        if remove:
            if all_builds:
                raise ValueError("remove works on one build at a time: give its instance_id")
            remove_build(driver, instance_id)
            print(f"Removed {instance_id}'s copy from the analysis graph", flush=True)
            return {"removed": instance_id}
        with connect() as conn:
            apply_migrations(conn)
            if all_builds:
                ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT instance_id FROM wiki.instances WHERE status = 'built'"
                        " ORDER BY created_at"
                    )
                ]
            else:
                ids = [instance_id]
            copied, failed = [], []
            for iid in ids:
                try:
                    copied.append(copy_build(conn, driver, iid, log=lambda m: print(m, flush=True)))
                except Exception as error:  # noqa: BLE001 (one bad build mustn't stop the rest)
                    if not all_builds:
                        raise
                    print(f"{iid}: failed: {error}", flush=True)
                    failed.append({"instance_id": iid, "error": str(error)})
    finally:
        driver.close()
    print(f"Copied {len(copied)} build(s) into the analysis graph", flush=True)
    return {"copied": copied, "failed": failed}
