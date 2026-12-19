# Our WeKnora build

`compose.yaml`'s `weknora-app` is Tencent's WeKnora v0.9.0 with `narratrace.patch`
compiled in (`Dockerfile`). Everything except the program itself (scripts, database
migrations, tools) is Tencent's own image, unchanged. The website (`weknora-frontend`) and
document reader (`weknora-docreader`) are still Tencent's.

## What the patch changes, and why

Most of the changes live in one new file, `internal/application/service/wiki_narratrace.go`,
so the patch is easy to carry to a new version. Each edited place has a note saying the
problem, why it matters and the fix.

1. **How much of each review the wiki reads.** Tencent's wiki builder kept only the first
   32,768 characters of a document (`maxContentForWiki`, fixed in the code). Most DHRs are
   far longer, so most of each review never reached the model. The limit now comes from
   `WEKNORA_WIKI_MAX_CONTENT_CHARS` (300,000 in `compose.yaml`; Tencent's 32,768 if unset).
   The review, WeKnora's instructions and its 32,768-token reply allowance must all fit in
   the model's window (131,072 tokens for `qwen-27b-bf16-graphs`), or the model server
   refuses the call. 300,000 characters is about 75,000 tokens. Longer prompts also mean
   fewer calls fit on the GPUs at once, so a build may run slower.
2. **Links across the whole wiki.** After each batch, Tencent's code only linked the
   batch's pages to each other (and to links they already had). Pages from different
   batches never linked up, so many pages looked unlinked. Now the batch's pages are linked
   to every page in the wiki, and every other page is linked to the batch's new pages. It
   is plain text matching, with no model calls. Pages outside the batch are changed under
   the same per-page lock WeKnora's own writers use, so no one's edit is overwritten.
3. **English folder examples.** The folder-planning prompt's examples were all Chinese,
   and Qwen sometimes copied them, giving Chinese folder names (25 Nov). They are now
   English. `f/dhr/O2/english_folders` stays as a safety net.
4. **More look-alikes when merging duplicates.** When deciding whether a new item is a page
   that already exists, the model was shown the 5 most similar page names
   (`dedupCandidateTopK`). Across 100 reviews the same agency is written many ways, so it
   is now 10.
5. **Work waiting for the model is never given up** (4 Dec 2026). Tencent's code gives
   each piece of model work a few retries (a knowledge-graph chunk 4 attempts, a review's
   wiki step 6 quick tries), then drops it, records it only in its `task_dead_letters`
   table and still counts the review as done. Our GPU can be unavailable for hours (2-3
   Dec: 15), so the DHRC-100 build lost the wiki pages of 31 reviews and part of its
   graph. The LLM gateway now answers WeKnora's calls with a 503 carrying
   `narratrace_model_unavailable` when the model is unavailable (no GPU yet, the job
   ended, Blythe unreachable). Such a failure never uses a retry: asynq is told it isn't
   a failure (`IsFailure` in `internal/router/task.go`, `internal/router/narratrace_task.go`)
   and tries the task again a minute later, and a wiki step goes back in the queue with its
   count unchanged (`requeueFailedOps`, section 3 of `wiki_narratrace.go`). Other errors
   keep Tencent's limits. `internal/types/narratrace_model_unavailable.go` recognises the
   marker. As a second safety net the pipeline itself runs a review again if it is still
   missing work when WeKnora goes quiet (`f/dhr/O2/completeness.py`).
6. **An unreachable gateway is an unavailable model** (12 Dec 2026). When the LLM gateway
   restarted, every call in flight failed with a refused or cut connection, and those
   counted against the task's retries like real failures. A call that never got a whole
   answer from `llm-gateway:8000` (WeKnora's "send request: ..." or "read response: ...")
   now counts as "model unavailable" too (`internal/types/narratrace_model_unavailable.go`).
7. **A summary is never given up while the model is unavailable** (12 Dec 2026). A summary
   task whose retries were already used up by other failures took its "model unavailable"
   attempt as its last, and the review's summary fell back to its first chunk (47 reviews in
   the DHRC-100 build). Such an attempt now hands the summary to a fresh task a minute later,
   leaving the review's "finalizing" count to that task, so the review is counted done once,
   when its summary is (`wiki_narratrace.go` section 4, `knowledge_process.go`).
8. **Running out of time is never a failure** (16 Dec 2026). In the DHRC-100 build of 14-16
   Dec, WeKnora dropped the wiki step of 93 of 100 reviews after 5 tries, every one failing
   with "context deadline exceeded": a wiki batch may run 60 minutes, and its calls waited at
   the gateway behind thousands of knowledge-graph calls. Rowan: "abolish these time based
   limits". A deadline now counts as the model being unavailable (item 5), so the work goes
   back in the queue with its tries untouched, however long the model takes. The time limits
   themselves stay, so a waiting task never holds one of WeKnora's worker slots for days.
   A dropped wiki step is now also saved with its time (it was year 1, which hid it from
   `f/dhr/O2/completeness.py`). (`types/narratrace_model_unavailable.go`, `wiki_ingest.go`)
9. **A review waiting on work nobody holds is finished, not failed** (19 Dec 2026). The 14 Dec
   DHRC-100 build failed on 19 Dec with 93 of 100 reviews complete. Four of the other seven
   sat "finalizing" with 1 to 3 follow-up tasks still counted, the model idle and nothing
   queued, until WeKnora's housekeeping failed them after 2 h 10 min. Housekeeping now queues
   such a review's unfinished summary and knowledge-graph tasks again (from WeKnora's own
   record of each task) and, when there are none, marks the review completed. A review whose
   wiki step is still waiting is never failed for waiting (the limit was 48 hours)
   (`knowledge_housekeeping_narratrace.go`).
10. **A knowledge-graph answer that can't be read is asked for again** (19 Dec 2026). Ten
   chunks of that build were dropped because the model's answer was not one valid JSON value
   (objects one after another instead of in a list, or cut off). Every retry got the same
   answer back, as the gateway keeps answers for three hours, so all four tries failed
   alike. Now complete objects outside a list are read as the list (only when the answer
   holds nothing else, so nothing is left out), and any other unreadable answer, or one in
   prose, is asked for again up to 4 times within the task, each ask worded differently so
   the cache can't repeat the answer, with twice the room if it was cut off
   (`chat_pipeline/narratrace_lenient_json.go`).
11. **A graph-database deadlock is waited out** (19 Dec 2026). Neo4j refuses one of two
   writes that lock the same entities ("DeadlockDetected") and asks for it to be tried again;
   WeKnora counted each as a failed try (18 on one review), and two chunks ran out. The write
   is now tried again in place, and one that still fails goes back in the queue without
   using a try (`wiki_narratrace.go` section 6, `types/narratrace_no_budget.go`).
12. **A task's last try is never spent on a passing fault** (19 Dec 2026). A task already on
   its last try has no retry left to keep, so "model unavailable", a deadline or a deadlock
   then dropped it. Item 7 covered summaries only. Any task now hands such a try over to a
   new, identical task a minute later (`router/narratrace_handover.go`). A worker that loses
   its hold on a task ("lease expired") no longer uses a try either.
13. **A wiki batch may run 12 hours** (19 Dec 2026; was 60 minutes). With item 8 a batch that
   ran out of time went back in the queue, but started its calls again from the first: on 18
   Dec the wiki step of some reviews was redone 5 to 7 times. Twelve hours lets a batch
   finish behind any backlog of knowledge-graph calls (`wiki_narratrace.go` section 5).

14. **Only the missed calls are repeated** (19 Dec 2026). Rowan: "why can't I just repeat
   the calls that are malformed/missed?" WeKnora's only way to redo anything was "reparse",
   the whole review. `POST /api/v1/knowledge/{id}/redo-missing` queues again just the
   summary and knowledge-graph chunk calls of a finished review that did not finish, and
   the review is completed again when they are. `f/dhr/O2/completeness.py` uses it
   (`knowledge_housekeeping_narratrace.go`, `handler/narratrace_redo.go`).

15. **Background work pauses while the model is down** (19 Dec 2026). Rowan: "there needs to
   be something in weknora like a pause function that stops the application from running
   anything while the LLM is down". WeKnora used to keep sending every call, be told "model
   unavailable" 90 seconds later, and come round again a minute after, for as long as the
   model was away (354,000 failed calls on 9-12 Dec). Now the first "model unavailable"
   answer pauses that model: its background calls wait inside WeKnora without being sent,
   except one at a time as a probe, which also keeps the gateway asking Blythe for a GPU.
   The first probe that is answered ends the pause. Housekeeping fails nothing while a
   model is paused or for 3 hours after. The log says `[ModelPause]` when a pause starts
   and ends (`models/limiter/narratrace_pause.go`, `models/chat/concurrency_wrapper.go`).

## Checks

The "WeKnora patch" workflow (`.github/workflows/weknora.yml`) applies the patch to a clean
v0.9.0, builds the program and runs the wiki, task-retry and knowledge-graph answer tests,
on every pull request. Merge only once it passes: the server builds the same code.

## Changing the patch

```bash
git clone --branch v0.9.0 https://github.com/Tencent/WeKnora.git && cd WeKnora
git apply ../4yp_platform/server/weknora-app/narratrace.patch
# edit, then:
git add -N . && git diff > ../4yp_platform/server/weknora-app/narratrace.patch
```

Then merge and run `sudo /opt/dhr/server/update.sh`, which rebuilds the image.

## Going back to Tencent's image

In `compose.yaml`, replace `weknora-app`'s `build:` and `image:` lines with
`image: wechatopenai/weknora-app:v0.9.0`, and run `update.sh`. Wikis are not affected: the
patch changes how new pages are written, not what is stored.
