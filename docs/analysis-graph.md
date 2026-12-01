# The analysis graph (Neo4j)

The project runs one Neo4j database. WeKnora builds its knowledge graphs in it, and each
finished wiki build's knowledge graph and wiki graph are also copied in, under labels of
their own, for exploring and analysing with Cypher and Neo4j's Graph Data Science (GDS)
library.

- **Where:** Neo4j Browser at `https://neo4j.<domain>`
- **Service:** `weknora-neo4j` in `compose.yaml` (Neo4j community edition, with the APOC and
  GDS plugins).
- **What fills it:** `f/dhr/O2/to_neo4j`, the last step of the O2 pipeline. It can also be run
  by hand. It reads the build's saved copy in the project database, never WeKnora.

Two kinds of nodes share the database:

- **WeKnora's own**, labelled `ENTITY<id>`. WeKnora reads and writes these while it builds.
  Look but don't change them: a change here changes that wiki's knowledge graph.
- **The analysis copy**, labelled `Build`, `Review`, `Entity` and `Page` (below). These are
  copies. Copying a build again replaces its previous copy, deleting a build
  (`f/dhr/O2/delete_wiki`) removes it here too, and the copy can always be rebuilt from the
  project database.

## Logging in

The whole team shares one login, `team`. Its password is in your `~/ACCOUNTS.txt` on the
server, under Neo4j.

1. Open `https://neo4j.<domain>`. The connection is already filled in
   (`neo4j+s://team@neo4j.<domain>:443`).
2. Type the password once and connect.

From then on that web browser reconnects by itself on every visit. Neo4j keeps the login in
the browser (`browser.retain_connection_credentials`, no time limit). Use `:server disconnect`
to forget it, for example on a shared computer.

Server admins also have the `neo4j` login (`WEKNORA_GRAPH_PASSWORD` in `.env`), which WeKnora
and Windmill use. The team login is made and kept up to date by `server/team.sh sync` (run by
`server/update.sh`) from `NEO4J_TEAM_PASSWORD` in `.env`. To change it, for example to shut
out someone who has left, change that value and run `sudo server/team.sh sync`. That updates
the login and everyone's `ACCOUNTS.txt`.

The community edition has no permissions, so both logins can change anything, WeKnora's
nodes included. Do your experiments in GDS's in-memory graphs or on new labels of your own,
and never run a query that deletes or edits without a label filter.

## Copying builds in

- **New builds:** the O2 pipeline copies each one when it finishes. If that copy fails, the
  build still counts as finished, and the report step says why the copy failed.
- **Builds made before this existed:** in Windmill, run `f/dhr/O2/to_neo4j` with
  `all_builds` ticked. That copies every build with status `built`.
- **One build:** run `f/dhr/O2/to_neo4j` with its `instance_id`.
- **Taking a copy out:** run it with that `instance_id` and `remove` ticked.

## What is in it

Every node has `instance_id`, so several builds sit side by side. Always filter on it.

| Node | What it is |
|---|---|
| `Build` | One wiki build: name, model, dataset, who made it, `complete` (false if a copy stopped half way), `copied_at` |
| `Review` | One review in the build (`doc_id`), linked `IN_BUILD` to its build |
| `Entity` | A person, agency, place, event or date from the knowledge graph. It has a second label from its kind: `Person`, `Professional`, `Agency`, `Place`, `Event`, `Date`, or `OrganisationType` for the type nodes |
| `Page` | A wiki page: title, type, summary, full text (`content`), aliases |

| Relationship | Meaning |
|---|---|
| `(Entity)-[:MENTIONED_IN]->(Review)` | The entity appears in that review |
| `(Entity)-[:REFERRED_TO]->(Entity)` and the others | Relations from `f/dhr/O2/graph.py`, in capitals (`SHARED_INFORMATION_WITH`, `INVOLVED_IN`, `DISCUSSED_AT`, `ARRESTED`, `PARENT_OF`, `IS_A`, ...). Each has `type` (as written), `count` and `reviews` (which reviews it came from) |
| `(Page)-[:LINKS_TO]->(Page)` | A link between two wiki pages. Links to pages that don't exist are left out |
| `(Page)-[:FROM_REVIEW]->(Review)` | The reviews a page was built from |
| `(Page)-[:ABOUT]->(Entity)` | The page's title or an alias names that entity in one of its reviews |

Entities are joined the same way the O2 app's Knowledge graph tab joins them
(`f/dhr/O2/entities.py`):

- A named organisation is one entity across every review that names it (`shared: true`).
- Each agency is linked `IS_A` to its type.
- People, events and dates stay with their own review, because pseudonyms like "Adult A"
  recur across reviews.
- Events have `date` (`YYYY-MM-DD`, `YYYY-MM` or `YYYY`) when the model found one.

## Starter queries

Set the build once per Browser session, then every query can use `$id`:

```
:param id => 'wiki-20261201-010000-ab12'
```

Builds available:

```cypher
MATCH (b:Build) RETURN b.instance_id, b.name, b.model, b.complete, b.copied_at
ORDER BY b.copied_at DESC
```

Agencies that appear in the most reviews:

```cypher
MATCH (a:Agency {instance_id: $id})
RETURN a.name, a.n_reviews ORDER BY a.n_reviews DESC LIMIT 25
```

One review's dated events, in order (the start of a timeline):

```cypher
MATCH (ev:Event {instance_id: $id})-[:MENTIONED_IN]->(:Review {doc_id: 'Mary - Bromley - 2018_a - DHR'})
WHERE ev.date IS NOT NULL
RETURN ev.date, ev.name ORDER BY ev.date
```

Agencies involved in a review that never shared information in it:

```cypher
MATCH (a:Agency {instance_id: $id})-[:MENTIONED_IN]->(v:Review)
WHERE NOT EXISTS {
  MATCH (a)-[s:SHARED_INFORMATION_WITH]-() WHERE v.doc_id IN s.reviews
}
RETURN v.doc_id, collect(a.name) AS never_shared
ORDER BY size(never_shared) DESC
```

Wiki pages nothing links to:

```cypher
MATCH (p:Page {instance_id: $id}) WHERE NOT ()-[:LINKS_TO]->(p)
RETURN p.page_type, p.title ORDER BY p.page_type, p.title
```

## Graph Data Science

GDS runs algorithms on an in-memory copy of a graph, so the stored nodes are never changed.
Project a graph, run an algorithm, and drop the projection when you have finished.

PageRank over one build's knowledge graph:

```cypher
MATCH (a:Entity {instance_id: $id})-[]->(b:Entity {instance_id: $id})
WITH gds.graph.project('kg', a, b, {}, {undirectedRelationshipTypes: ['*']}) AS g
RETURN g.nodeCount, g.relationshipCount
```

```cypher
CALL gds.pageRank.stream('kg') YIELD nodeId, score
RETURN gds.util.asNode(nodeId).name AS entity, score ORDER BY score DESC LIMIT 20
```

```cypher
CALL gds.graph.drop('kg')
```

Reviews that share the most named organisations:

```cypher
MATCH (e:Entity {instance_id: $id, shared: true})-[:MENTIONED_IN]->(v:Review)
WITH gds.graph.project('reviews', v, e) AS g RETURN g.nodeCount
```

```cypher
CALL gds.nodeSimilarity.stream('reviews') YIELD node1, node2, similarity
RETURN gds.util.asNode(node1).doc_id AS review, gds.util.asNode(node2).doc_id AS similar,
       similarity ORDER BY similarity DESC LIMIT 20
```

```cypher
CALL gds.graph.drop('reviews')
```

Measures the project reports should come from Windmill scripts, such as
`f/dhr/O2/run_analysis`, because those runs can be repeated and are versioned. Use the Browser
to try ideas out. Once a query proves useful, move it into a script.
