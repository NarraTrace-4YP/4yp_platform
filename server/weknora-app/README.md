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

## Checks

The "WeKnora patch" workflow (`.github/workflows/weknora.yml`) applies the patch to a clean
v0.9.0, builds the program and runs the wiki tests, on every pull request. The patch was
written without a Go 1.26 toolchain to hand, so that job is its first compile: merge only
once it passes.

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
