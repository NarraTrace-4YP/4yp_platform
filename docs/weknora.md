# WeKnora

[WeKnora](https://github.com/Tencent/WeKnora) is a knowledge-base website. Its wiki mode
reads the documents you upload and writes linked pages about the people, organisations,
concepts and events in them, with a summary page for each document and a graph of how they
connect. Every page cites the parts of the reviews it came from.

On the server it lives at `https://weknora.<domain>`.

## Logging in

`server/team.sh sync` gives everyone in `server/team.txt` a WeKnora login. Look in
`~/ACCOUNTS.txt` on the server:

- The email is the same as your Windmill one.
- The password is your usual one, unless the file gives a separate WeKnora password. WeKnora
  needs at least one letter and one number in a password, and a few of the generated ones
  had no number.

You can't sign up on the website itself. The Caddyfile blocks the sign-up API, because
anyone with an account could spend the team's GPU time. To add someone, put them in
`team.txt` and run `sudo /opt/dhr/server/team.sh sync`. `team.sh remove` also locks their
WeKnora login.

The first admin in `team.txt` is WeKnora's system admin. They can reset passwords and
disable accounts from WeKnora's own admin pages.

## The model (nothing to set up)

You don't set anything up in WeKnora. The only thing you need is your Blythe set-up in
Windmill: check it with `f/dhr/tools/blythe_check`. Then run the O2 pipeline.

How it works: WeKnora calls the model through the LLM gateway (`gateway/README.md`), and
each call runs on your own Blythe account. Each person has **one** model entry in the team
space, `Qwen (<you>)`, used by all of their builds. The pipeline's first step makes it if
you have none and, at every build, points it at the model chosen (the pipeline's `model`
input: model name = the gateway's key, e.g. `qwen-27b-bf16-graphs`, with its context
window and background concurrency) and sets its API key to your **gateway key**
(`ntk_<you>_...`). The gateway hands that key out to your own Windmill run, and it does
nothing but call the gateway as you. Behind it the gateway keeps an encrypted copy of your
Blythe set-up, refreshed at every build (`gateway/keys.py`). No Windmill token is made.

You run **one wiki build at a time**. Your builds share that one entry, and each build
stamps its id on it (an `X-NarraTrace-Build` header WeKnora sends with every model call), so
each call is recorded against the build that made it (see "Model call history" below). A
new build while one of yours is still running stops at `check_setup` and says which. Wait
for it to finish, or delete it with `f/dhr/O2/delete_wiki`. A build whose pipeline was
cancelled still counts as running until you delete it.

If you made `Qwen (<you>)` yourself before 1 Dec 2026, or the pipeline made it with a
Windmill token, your next build switches its API key to your gateway key. You can then
delete the old token in Windmill (Account settings → Tokens, "NarraTrace WeKnora model
entries").

Entries the pipeline made per model before 29 Nov (e.g. `Qwen3.8 27B BF16 (<you>)`) are
left alone, because wikis built before then still use them. Delete one in WeKnora only once
no wiki you want to keep uses it.

WeKnora's "test connection" button on your entry gives up after 30 seconds, while a model
that isn't running takes minutes to start. The pipeline starts the model and waits for it
itself, so you never need that button.

## Making a wiki

The O2 pipeline in Windmill (`f/dhr/O2/pipeline`) does all of this for you, with the
settings in `f/dhr/O2/kb_settings.py`. By hand:

1. Create a knowledge base and pick the model above as its chat model.
2. In its indexing settings, turn **Wiki** on and the vector and keyword indexes off. The
   gateway has no embedding model, and the wiki doesn't need one.
3. Upload the reviews (Markdown works best). Each one is read, then the wiki is built in
   the background. The Wiki and Graph tabs fill in as it goes.

A knowledge base belongs to the space it was made in. Everyone starts with a personal
space. To share one with the team, invite them to your space from its members page.

Each review is uploaded whole, as one Markdown file. WeKnora's wiki builder reads only the
first part of each file. Tencent's version stops at 32,768 characters, which cut most DHRs
short; since 1 Dec 2026 the server runs our own build of WeKnora (`server/weknora-app`),
which reads `WEKNORA_WIKI_MAX_CONTENT_CHARS` characters (300,000 in `compose.yaml`).
`check_setup` reports how many reviews are still longer (`n_longer_than_wiki_reads`).

### Our WeKnora build

`server/weknora-app/narratrace.patch` changes five things compiled into WeKnora v0.9.0
(`server/weknora-app/README.md` has the details): the read limit above, links across the
whole wiki rather than one batch at a time, English examples in the folder-planning prompt
(no more Chinese folder names), 10 instead of 5 look-alike pages offered when merging
duplicates, and (4 Dec 2026) work waiting for the model is never given up (below).
`server/update.sh` builds the image; the first build takes a while.

## No work is dropped (4 Dec 2026)

Before 4 Dec, a long wait for a GPU could make WeKnora give up on part of a build and the
pipeline still mark it built: the DHRC-100 build lost all wiki pages for 31 of its 100
reviews and part of its knowledge graph during a 15-hour wait. Now:

- **WeKnora keeps the work.** The gateway tells WeKnora "model unavailable" while there is
  no GPU, and our WeKnora build tries the call again a minute later without using up a
  retry, for as long as it takes. Errors that retrying can't fix (a prompt too long, a
  refused request) still end the work after WeKnora's usual retries.
- **A build isn't built until nothing is missing.** When WeKnora goes quiet, `check_wiki`
  looks for reviews WeKnora failed, reviews with no summary page (WeKnora writes one per
  review), and work WeKnora gave up on (its `task_dead_letters` table, which the pipeline's
  login may read). Each such review is run again in WeKnora (its chunks, graph and wiki
  pages are redone) and the build keeps building; the O2 app's status note says which and
  why, and `wiki.repairs` keeps a row per re-run. A review still missing work after 3
  re-runs fails the build, naming it, rather than the build counting as built.
- **The O2 app counts calls honestly.** Calls "not answered at first" (most: no GPU yet,
  sent again and answered later) are shown apart from calls **never answered**.

To finish an older build that was marked built with work missing, run the flow
`f/dhr/O2/repair` with its `instance_id` (you must have made it). It runs only the reviews
missing work again, in place, then checks the build like a new one and copies it into the
analysis graph again. A build with nothing missing is left as it is.

## Deleting a wiki

Run `f/dhr/O2/delete_wiki` in Windmill with the build's `instance_id` (from the O2 app's
Wikis tab) as both `instance_id` and `confirm`. It stops the build's pipeline run if it is
still going, deletes the knowledge base in WeKnora (files, chunks, wiki pages and graph),
removes its entities from the graph database, and deletes the build's copy from the
database, so it disappears from the O2 app. Only the person who made a build (or a
Windmill workspace admin) can delete it,
and the public O2 app can't delete anything. Deleting a knowledge base in WeKnora's own
pages instead leaves the build in the O2 app.

## Knowledge graph

Besides the wiki, WeKnora can build a knowledge graph: for every chunk of every review, the
model lists the people, agencies, places and events in it, and the relationships between
them. This is different from the wiki's page-link graph (the Graph tab in the O2 app shows
the links between wiki pages). The O2 pipeline turns it on for every build (input
`knowledge_graph`, default on). The relationship types and the worked example the model
learns from are in `f/dhr/O2/graph.py`.

It needs a graph database: the **weknora-neo4j** service. Without it, WeKnora's knowledge
base settings say "Knowledge graph database is not enabled" and the pipeline's first step
stops. To turn it on (once, on the server):

```bash
cd ~/4yp_platform            # wherever the repository is on the server
git pull
server/update.sh             # adds WEKNORA_GRAPH_PASSWORD to .env and starts weknora-neo4j
docker compose ps weknora-neo4j weknora-app     # both should say "healthy"
```

Then, in WeKnora, open any knowledge base's settings: the knowledge graph section should no
longer show the warning, and Settings → System Info should list the graph database as Neo4j.
Graphs made in WeKnora's own website also need their relationship types and example filled
in there; the pipeline fills them in itself.

Each check of a build also copies its graph from Neo4j into the project database
(`wiki.kg_nodes`, `wiki.kg_relations`), and the O2 app's **Knowledge graph** tab shows it in
3D. Windmill reads Neo4j with the password in the secret variable
`f/dhr/weknora_graph_password`, which `server/update.sh` copies from `.env`. Until then the
checks say "No Neo4j password" in their result and carry on without the graph.

The graph costs a model call per chunk, on top of the wiki's. At WeKnora's default
`chunk_size` of 512 characters that is about 250 calls for a typical review, so a larger
`chunk_size` (2,000, say) makes it about four times cheaper. The pipeline's first step
(`check_setup`) estimates the calls before anything starts.

## "An error occurred" (nginx) in WeKnora

If WeKnora's pages show nginx's "An error occurred. Sorry, the page you are looking for is
currently unavailable", the website can't reach `weknora-app`. Usually `weknora-app` was
recreated and got a new address on the Docker network, and the website's web server still
has the old one (it looks it up only when it starts). Restart the website:

```bash
docker compose restart weknora-frontend
```

`compose.yaml` now restarts it by itself whenever `docker compose up` restarts `weknora-app`.

## Model call history

Every model call is recorded by the LLM gateway (`GET /calls`, `gateway/README.md`): when it
was sent, which wiki build it was for, which step of the wiki build it was (writing a page,
filing pages into folders, extracting the knowledge graph... `gateway/purposes.py` tells
them apart by WeKnora's prompts), tokens in and out, how long it took, the model job on
Blythe, and whether it was answered, failed or timed out. Not the prompts or answers.

While a build runs, `check_wiki` copies its calls into `wiki.model_calls` at every check,
and the O2 app's **Wikis** tab shows them under the build: totals per wiki step and the
calls themselves. For a build from before 29 Nov 2026 (no stamp), its creator can run
`f/dhr/O2/model_calls` with its `instance_id`: calls are then matched by who ran it, its
model and when it ran, and the app says so. Only answered calls were recorded before then,
without the step.

## Watching the model calls

WeKnora writes every model call it makes, in full, to its LLM debug log: the messages it
sent, the answer (or the error) and how long it took, one file per request, deleted after
7 days. On the server, from the platform folder:

```bash
docker compose exec weknora-app sh -c 'ls -t /data/files/llm_debug | head'             # newest first
docker compose exec weknora-app sh -c 'tail -f "/data/files/llm_debug/$(ls -t /data/files/llm_debug | head -1)"'
docker compose exec weknora-app sh -c 'grep -l -i error /data/files/llm_debug/* | head' # calls that failed
```

The files hold review text, so they stay on the server. On Blythe,
`narratrace-slurm/watch_prompts.py` shows the same calls arriving at the model.

## Watching it work

On the server:

```bash
docker compose logs -f weknora-app       # what WeKnora is doing, and any errors
docker compose logs -f llm-gateway       # requests going to the model and replies coming back
```

## How it runs

Five services in `compose.yaml`, all reached only through Caddy:

- **weknora-frontend**: the website.
- **weknora-app**: the API and the background jobs that build wikis.
- **weknora-docreader**: turns uploaded files into text.
- **weknora-redis**: WeKnora's job queue.
- **weknora-neo4j**: the knowledge graph's database (no port opened on the server).

There is also **weknora-db-init**, which runs once at each start. It creates the
`weknora` database and login in the shared Postgres if they are missing, then exits.

WeKnora's data is the `weknora` database plus the uploaded files in the `weknora-files`
volume and the graph in the `weknora-neo4j-data` volume. Its secrets are the `WEKNORA_*` settings in `.env`. `server/weknora.sh env` fills
them in; `setup.sh` and `update.sh` run it.

Never change `WEKNORA_AES_KEY`. It encrypts the API keys saved in WeKnora (everyone's
gateway key), and those can't be read without it. If it is lost, every build sets the keys
again.

Together these services are limited to about 4 GB of memory (Neo4j's 1 GB included). Check `docker stats` after the
first big upload.

## Upgrading

Change the version (`v0.9.0`) on all three `wechatopenai/weknora-*` images in `compose.yaml`
together. Read WeKnora's release notes first, then run `server/update.sh`. WeKnora updates
its own database tables when it starts.

WeKnora's own set-up uses ParadeDB 0.25. Ours is 0.26, which is fine for the wiki. If
keyword search ever misbehaves, this version difference is the first thing to check.
