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

## Checks

The "WeKnora patch" job in `.github/workflows/checks.yml` applies the patch to a clean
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
