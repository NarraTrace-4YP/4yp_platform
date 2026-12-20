"""O2 stage 5, shared: copy a wiki build into the project's graph database (weknora-neo4j).

Rowan, 1 Dec 2026: the knowledge graph and the wiki graph of each build are copied into the
one Neo4j the project runs (the same database WeKnora builds in, under labels of their own),
for the team to explore in Neo4j Browser (neo4j.<domain>) and analyse
with Cypher and Graph Data Science. It is a copy, read from the project database (the build's
saved pages and graph: wiki.pages, wiki.links, wiki.page_sources, wiki.kg_nodes,
wiki.kg_relations), never from WeKnora's own nodes, and it only ever writes or deletes nodes
labelled Build, Review, Entity or Page, so it never touches WeKnora's ENTITY<id> nodes. Copying a
build again replaces its previous copy; every build can be rebuilt with f/dhr/O2/to_neo4j.

What goes in (every node has instance_id, so several builds sit side by side; uid is unique):

  (:Build {instance_id, name, model, dataset, reviews, created_by, status, complete, ...})
  (:Review {doc_id})-[:IN_BUILD]->(:Build)

  The knowledge graph, joined across reviews as the O2 app's Knowledge graph tab shows it
  (f/dhr/O2/entities.py): a named organisation is one entity in every review that names it,
  each agency links to a node for its type, and people, events and dates stay with their
  review (pseudonyms such as "Adult A" recur across reviews).
  (:Entity {name, kind, attributes, date, n_chunks, reviews, n_reviews, shared})
      with a second label from its kind: Person, Professional, Agency, Place, Event, Date,
      or OrganisationType for the type nodes
  (:Entity)-[:MENTIONED_IN]->(:Review)
  (:Entity)-[:REFERRED_TO | :SHARED_INFORMATION_WITH | :INVOLVED_IN | :IS_A | ...]->(:Entity)
      one relationship type per relation name in f/dhr/O2/graph.py, in capitals; each has
      type (the name as written), count (how many times it was found) and reviews (where)

  The wiki graph: (:Page {slug, title, page_type, summary, content, aliases, ...})
  (:Page)-[:LINKS_TO]->(:Page)        links to pages that don't exist are left out
  (:Page)-[:FROM_REVIEW]->(:Review)   the reviews the page was built from
  (:Page)-[:ABOUT]->(:Entity)         a page whose title names an entity of one of its reviews

The copy is not one transaction (a large build would be too big for one): the Build node
says complete: false until the last step, so a copy that stopped half way shows as such.
Copying it again fixes it.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict

from .entities import IS_A, describe, kind_of, tidy_name, type_key
from .kgraph import URI, USER, GraphUnavailable, password

BATCH = 1000
PAGE_BATCH = 200  # pages carry their whole text
LABELS = ("Build", "Review", "Entity", "Page")

# The second label of an entity, from its "Kind: ..." detail.
KIND_LABELS = {
    "person": "Person",
    "professional": "Professional",
    "agency": "Agency",
    "organisation": "Agency",
    "organization": "Agency",
    "service": "Agency",
    "place": "Place",
    "event": "Event",
    "date": "Date",
}
_DATE = re.compile(r"^\s*date\s*:\s*(\d{4}(?:-\d{2}(?:-\d{2})?)?)\b", re.IGNORECASE)


# ---------------------------------------------------------------- reading the build


INSTANCE_SQL = """
SELECT instance_id, name, created_by, created_at, dataset, reviews, model, status, finished_at
FROM wiki.instances WHERE instance_id = %s
"""
INSTANCE_COLUMNS = (
    "instance_id",
    "name",
    "created_by",
    "created_at",
    "dataset",
    "reviews",
    "model",
    "status",
    "finished_at",
)
QUERIES = {
    "documents": "SELECT doc_id FROM wiki.documents WHERE instance_id = %s ORDER BY doc_id",
    "nodes": "SELECT doc_id, name, attributes, n_chunks FROM wiki.kg_nodes WHERE instance_id = %s",
    "relations": (
        "SELECT doc_id, source, target, type FROM wiki.kg_relations WHERE instance_id = %s"
    ),
    "pages": """
        SELECT slug, title, page_type, status, summary, content, aliases, category_path,
               jsonb_array_length(chunk_refs), updated_at
        FROM wiki.pages WHERE instance_id = %s
    """,
    "links": "SELECT source_slug, target_slug FROM wiki.links WHERE instance_id = %s",
    "sources": "SELECT slug, doc_id FROM wiki.page_sources WHERE instance_id = %s",
}


def read_build(conn, instance_id: str) -> dict:
    """Everything the copy needs from the project database, as plain rows."""
    row = conn.execute(INSTANCE_SQL, (instance_id,)).fetchone()
    if not row:
        raise ValueError(f"No wiki build {instance_id!r} in wiki.instances")
    rows = {name: conn.execute(sql, (instance_id,)).fetchall() for name, sql in QUERIES.items()}
    return {"instance": dict(zip(INSTANCE_COLUMNS, row)), **rows}


# ---------------------------------------------------------------- what goes into Neo4j


def rel_type(name: str) -> str:
    """A relation name as a Neo4j relationship type: "Shared information with" ->
    SHARED_INFORMATION_WITH. Only capitals, digits and underscores, so it is safe to put
    into a query."""
    t = re.sub(r"[^A-Za-z0-9]+", "_", name or "").strip("_").upper()
    if not t:
        return "RELATED_TO"
    return f"R_{t}" if t[0].isdigit() else t


def event_date(attributes) -> str | None:
    """The "Date: YYYY-MM-DD" (or YYYY-MM, YYYY) detail graph.py asks for on events."""
    for attribute in attributes or []:
        m = _DATE.match(str(attribute))
        if m:
            return m.group(1)
    return None


def _text_list(value) -> list[str]:
    """A jsonb list as a list of strings (Neo4j stores lists of one type only)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return [value]
    out = []
    for item in value or []:
        out.append(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))
    return out


def _when(value) -> str | None:
    return value.isoformat() if isinstance(value, (dt.date, dt.datetime)) else value


def build_payload(data: dict) -> dict:
    """The nodes and relationships for one build, ready to write (no Neo4j needed)."""
    inst = data["instance"]
    iid = inst["instance_id"]

    def uid(kind: str, key: str) -> str:
        return f"{iid}|{kind}|{key}"

    # Reviews: the ones uploaded, plus any the graph or pages name.
    doc_ids = {d for (d,) in data["documents"]}
    doc_ids |= {r[0] for r in data["nodes"]} | {d for _, d in data["sources"]}
    reviews = [{"uid": uid("review", d), "instance_id": iid, "doc_id": d} for d in sorted(doc_ids)]

    # Entities, joined as f/dhr/O2/entities.assemble does, but keeping which review each
    # relationship came from.
    entities: dict[str, dict] = {}
    spellings: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    key_of: dict[tuple[str, str], str] = {}
    relations: dict[tuple[str, str, str], dict] = {}

    def relate(a: str, b: str, name: str, doc_id: str) -> None:
        r = relations.setdefault((a, b, name), {"count": 0, "reviews": set()})
        r["count"] += 1
        r["reviews"].add(doc_id)

    for doc_id, name, attributes, n_chunks in data["nodes"]:
        if not tidy_name(name):
            continue
        attributes = _text_list(attributes)
        key, type_name = describe(doc_id, name, attributes, True)
        key_of[(doc_id, name)] = key
        spellings[key][name.strip()] += 1
        e = entities.setdefault(
            key,
            {"reviews": set(), "attributes": [], "n_chunks": 0, "kind": None, "date": None},
        )
        e["reviews"].add(doc_id)
        e["n_chunks"] += int(n_chunks or 0)
        e["kind"] = e["kind"] or kind_of(attributes)
        e["date"] = e["date"] or event_date(attributes)
        for a in attributes:
            if a not in e["attributes"] and len(e["attributes"]) < 20:
                e["attributes"].append(a)
        if type_name:
            tkey = type_key(type_name)
            t = entities.setdefault(
                tkey,
                {
                    "reviews": set(),
                    "attributes": [],
                    "n_chunks": 0,
                    "kind": "organisation type",
                    "date": None,
                    "name": type_name,
                    "is_type": True,
                },
            )
            t["reviews"].add(doc_id)
            relate(key, tkey, IS_A, doc_id)
    for doc_id, source, target, name in data["relations"]:
        a, b = key_of.get((doc_id, source)), key_of.get((doc_id, target))
        if a and b and a != b:
            relate(a, b, name, doc_id)

    entity_rows, mentions = [], []
    by_name: dict[str, list[str]] = defaultdict(list)  # tidy name -> entity keys, for ABOUT
    for key, e in entities.items():
        is_type = e.get("is_type", False)
        name = e["name"] if is_type else max(spellings[key].items(), key=lambda kv: kv[1])[0]
        label = "OrganisationType" if is_type else KIND_LABELS.get(e["kind"] or "")
        docs = sorted(e["reviews"])
        entity_rows.append(
            {
                "label": label,
                "props": {
                    "uid": uid("entity", key),
                    "instance_id": iid,
                    "key": key,
                    "name": name,
                    "kind": e["kind"],
                    "attributes": e["attributes"],
                    "date": e["date"],
                    "n_chunks": e["n_chunks"],
                    "reviews": docs,
                    "n_reviews": len(docs),
                    "shared": key.startswith("*␟"),
                    "is_type": is_type,
                },
            }
        )
        if not is_type:
            for d in docs:
                mentions.append({"e": uid("entity", key), "v": uid("review", d)})
            for spelling in spellings[key]:
                by_name[tidy_name(spelling)].append(key)

    relation_rows = [
        {
            "rel": rel_type(name),
            "a": uid("entity", a),
            "b": uid("entity", b),
            "props": {
                "instance_id": iid,
                "type": name,
                "count": r["count"],
                "reviews": sorted(r["reviews"]),
            },
        }
        for (a, b, name), r in sorted(relations.items())
    ]

    # The wiki graph.
    page_docs: dict[str, set[str]] = defaultdict(set)
    for slug, doc_id in data["sources"]:
        page_docs[slug].add(doc_id)
    pages, about = [], []
    slugs = set()
    for (
        slug,
        title,
        page_type,
        status,
        summary,
        content,
        aliases,
        category,
        n_refs,
        updated,
    ) in data["pages"]:
        slugs.add(slug)
        alias_list = _text_list(aliases)
        pages.append(
            {
                "uid": uid("page", slug),
                "instance_id": iid,
                "slug": slug,
                "title": title,
                "page_type": page_type,
                "status": status,
                "summary": summary,
                "content": content,
                "aliases": alias_list,
                "category_path": _text_list(category),
                "n_citations": int(n_refs or 0),
                "updated_at": _when(updated),
                "reviews": sorted(page_docs.get(slug, ())),
            }
        )
        # ABOUT: the page's title (or an alias) names an entity found in one of its reviews.
        docs = page_docs.get(slug, set())
        seen = set()
        for text in [title, *alias_list]:
            for key in by_name.get(tidy_name(text or ""), []):
                if key in seen or (docs and not docs & entities[key]["reviews"]):
                    continue
                seen.add(key)
                about.append({"p": uid("page", slug), "e": uid("entity", key)})
    links = [
        {"a": uid("page", s), "b": uid("page", t)}
        for s, t in data["links"]
        if s in slugs and t in slugs and s != t
    ]
    page_reviews = [
        {"p": uid("page", slug), "v": uid("review", d)}
        for slug, docs in page_docs.items()
        if slug in slugs
        for d in sorted(docs)
    ]

    build = {
        "uid": iid,
        "instance_id": iid,
        "name": inst["name"],
        "created_by": inst["created_by"],
        "created_at": _when(inst["created_at"]),
        "finished_at": _when(inst["finished_at"]),
        "dataset": inst["dataset"],
        "reviews": inst["reviews"],
        "model": inst["model"],
        "status": inst["status"],
        "complete": False,
    }
    return {
        "build": build,
        "reviews": reviews,
        "entities": entity_rows,
        "mentions": mentions,
        "relations": relation_rows,
        "pages": pages,
        "links": links,
        "page_reviews": page_reviews,
        "about": about,
        "broken_links": len(data["links"]) - len(links),
    }


# ---------------------------------------------------------------- writing to Neo4j


def open_driver():
    """A driver for the project's Neo4j (weknora-neo4j), with WeKnora's login."""
    try:
        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(
            URI, auth=(USER, password()), connection_timeout=10, notifications_min_severity="OFF"
        )
        driver.verify_connectivity()
    except GraphUnavailable:
        raise
    except Exception as error:  # noqa: BLE001
        raise GraphUnavailable(
            f"can't reach the graph database at {URI}: {error}. Is weknora-neo4j running?"
            " (docker compose ps weknora-neo4j)"
        ) from error
    return driver


def setup_statements() -> list[str]:
    """Uniqueness on uid (so the MATCHes below are fast) and an index on instance_id."""
    out = []
    for label in LABELS:
        low = label.lower()
        out.append(
            f"CREATE CONSTRAINT {low}_uid IF NOT EXISTS FOR (n:{label}) REQUIRE n.uid IS UNIQUE"
        )
        out.append(f"CREATE INDEX {low}_instance IF NOT EXISTS FOR (n:{label}) ON (n.instance_id)")
    return out


def delete_statements() -> list[str]:
    """Remove one build's copy, a few thousand nodes per transaction. Run outside a
    transaction (session.run), as CALL ... IN TRANSACTIONS needs."""
    return [
        f"MATCH (n:{label} {{instance_id: $id}}) CALL (n) {{ DETACH DELETE n }}"
        " IN TRANSACTIONS OF 2000 ROWS"
        for label in ("Entity", "Page", "Review", "Build")
    ]


def write_steps(payload: dict) -> list[tuple[str, str, list, int]]:
    """(what, Cypher, rows, batch size) in the order they must run. Each Cypher takes
    $rows; relationship types and labels come from rel_type / KIND_LABELS only."""
    steps: list[tuple[str, str, list, int]] = [
        ("build", "UNWIND $rows AS r CREATE (b:Build) SET b = r", [payload["build"]], 1),
        (
            "reviews",
            "UNWIND $rows AS r CREATE (v:Review) SET v = r"
            " WITH v, r MATCH (b:Build {uid: r.instance_id}) CREATE (v)-[:IN_BUILD]->(b)",
            payload["reviews"],
            BATCH,
        ),
    ]
    by_label: dict[str | None, list] = defaultdict(list)
    for row in payload["entities"]:
        by_label[row["label"]].append(row["props"])
    for label, rows in sorted(by_label.items(), key=lambda kv: kv[0] or ""):
        labels = f"Entity:{label}" if label else "Entity"
        steps.append(
            (
                f"entities ({label or 'no kind'})",
                f"UNWIND $rows AS r CREATE (e:{labels}) SET e = r",
                rows,
                BATCH,
            )
        )
    steps.append(
        (
            "mentions",
            "UNWIND $rows AS r MATCH (e:Entity {uid: r.e}) MATCH (v:Review {uid: r.v})"
            " CREATE (e)-[:MENTIONED_IN]->(v)",
            payload["mentions"],
            BATCH,
        )
    )
    by_rel: dict[str, list] = defaultdict(list)
    for row in payload["relations"]:
        by_rel[row["rel"]].append({"a": row["a"], "b": row["b"], "props": row["props"]})
    for rel, rows in sorted(by_rel.items()):
        steps.append(
            (
                f"relations ({rel})",
                "UNWIND $rows AS r MATCH (a:Entity {uid: r.a}) MATCH (b:Entity {uid: r.b})"
                f" CREATE (a)-[x:{rel}]->(b) SET x = r.props",
                rows,
                BATCH,
            )
        )
    steps += [
        ("pages", "UNWIND $rows AS r CREATE (p:Page) SET p = r", payload["pages"], PAGE_BATCH),
        (
            "page links",
            "UNWIND $rows AS r MATCH (a:Page {uid: r.a}) MATCH (b:Page {uid: r.b})"
            " CREATE (a)-[:LINKS_TO]->(b)",
            payload["links"],
            BATCH,
        ),
        (
            "page reviews",
            "UNWIND $rows AS r MATCH (p:Page {uid: r.p}) MATCH (v:Review {uid: r.v})"
            " CREATE (p)-[:FROM_REVIEW]->(v)",
            payload["page_reviews"],
            BATCH,
        ),
        (
            "pages about entities",
            "UNWIND $rows AS r MATCH (p:Page {uid: r.p}) MATCH (e:Entity {uid: r.e})"
            " CREATE (p)-[:ABOUT]->(e)",
            payload["about"],
            BATCH,
        ),
    ]
    return steps


def _write(tx, cypher: str, rows: list) -> None:
    tx.run(cypher, rows=rows).consume()


def remove_build(driver, instance_id: str) -> None:
    with driver.session() as session:
        for cypher in delete_statements():
            session.run(cypher, id=instance_id).consume()


def write_build(driver, payload: dict, log=print) -> dict:
    """Replace the build's copy in Neo4j with this payload. Returns what was written."""
    iid = payload["build"]["instance_id"]
    with driver.session() as session:
        for cypher in setup_statements():
            session.run(cypher).consume()
    remove_build(driver, iid)
    counts: dict[str, int] = {}
    with driver.session() as session:
        for what, cypher, rows, size in write_steps(payload):
            for start in range(0, len(rows), size):
                session.execute_write(_write, cypher, rows[start : start + size])
            counts[what] = len(rows)
            if rows:
                log(f"  {what}: {len(rows)}")
        session.execute_write(
            _write,
            "UNWIND $rows AS r MATCH (b:Build {uid: r.id})"
            " SET b.complete = true, b.copied_at = datetime()",
            [{"id": iid}],
        )
    return counts


def copy_build(conn, driver, instance_id: str, log=print) -> dict:
    """Read one build from the project database and replace its copy in Neo4j."""
    data = read_build(conn, instance_id)
    payload = build_payload(data)
    log(
        f"{instance_id} ({data['instance']['name']}): {len(payload['entities'])} entities,"
        f" {len(payload['relations'])} relationships, {len(payload['pages'])} pages,"
        f" {len(payload['links'])} page links"
    )
    counts = write_build(driver, payload, log=log)
    entity_steps = sum(v for k, v in counts.items() if k.startswith("entities"))
    relation_steps = sum(v for k, v in counts.items() if k.startswith("relations"))
    return {
        "instance_id": instance_id,
        "name": data["instance"]["name"],
        "status": data["instance"]["status"],
        "reviews": counts.get("reviews", 0),
        "entities": entity_steps,
        "relationships": relation_steps,
        "pages": counts.get("pages", 0),
        "page_links": counts.get("page links", 0),
        "pages_about_entities": counts.get("pages about entities", 0),
        "broken_page_links_left_out": payload["broken_links"],
    }
