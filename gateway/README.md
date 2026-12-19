# LLM gateway

An OpenAI-style API to the team's model on Blythe. Code calls it like any OpenAI-compatible
service (the `openai` client, or LangChain's `ChatOpenAI`), and the gateway does the rest:
it logs in to Blythe **as the caller**, starts their model job if it isn't running, sends
the question, and returns the answer. Nobody's code needs to know about SLURM, 2FA or run
folders.

```text
your code ──HTTP──> llm-gateway (project server) ──SSH, as you──> Blythe: your llm_serve job (GPU)
          <──────── OpenAI-style answer <───────── inbox/ outbox/ files <─────────
```

## Using it

You need your own Blythe account set up first (`f/dhr/README.md`: your `u/<you>/blythe_*`
variables, SCRTP's agreement, and `~/narratrace` on Blythe).

**In a Windmill script**, use the helper in `f/dhr/llm.py`. It finds the gateway and uses the
run's own token, so the work runs on the Blythe account of whoever runs the script:

```python
from ..llm import MODEL, chat_model, client  # adjust the dots to your folder depth

reply = client().chat.completions.create(
    model=MODEL, messages=[{"role": "user", "content": "Summarise this section: ..."}]
)
print(reply.choices[0].message.content)

agent_model = chat_model(temperature=0)  # LangChain ChatOpenAI, e.g. for LangGraph
```

Pin `openai` (for `client`) or `langchain-openai` (for `chat_model`) in the script's
dependency block, at the versions in `uv.lock`. To try it without writing anything, run
`f/dhr/tools/llm_chat` in Windmill.

**From your laptop**, open a tunnel and use a Windmill token you made (Windmill: Account
settings > Tokens):

```sh
ssh -N -L 8100:127.0.0.1:8100 <you>@windmill.rshields.xyz
export NARRATRACE_LLM_URL=http://127.0.0.1:8100/v1 WINDMILL_TOKEN=<your token>
```

Then `f/dhr/llm.py`'s `client()` and `chat_model()` work as they do in Windmill.

## What it supports

`POST /v1/chat/completions`, with:

- chat messages (system, user, assistant, tool; `developer` is treated as system);
- `max_tokens` / `max_completion_tokens` (default 1,024), `temperature`, `top_p`, `stop`, `seed`;
- `response_format`: `json_object`, or `json_schema` (the answer always parses);
- `tools` and `tool_choice` `auto` or `none`: Qwen's tool calls come back as OpenAI
  `tool_calls`, so LangChain's `bind_tools` and LangGraph agents work;
- two extras (`extra_body=` in the openai client): `"labels": ["A", "B"]` answers with one
  label and gives each label's probability (`message.label_probabilities`), like stage 5's
  questions; `"thinking": true` lets Qwen think first (`message.reasoning_content`).

Refused rather than ignored: streaming, `n` above 1, log-probabilities, frequency/presence
penalties, images, and forcing a particular tool. `GET /v1/models` names the model;
`GET /status` shows your job and waiting calls; `GET /usage` your calls and tokens so far;
`GET /calls` your calls one by one (`?build=<instance_id>`, `?model=`, `?since=`/`?until=` in
Unix seconds), each with its wiki build (the `X-NarraTrace-Build` header, which WeKnora
sends from your model entry while a build runs), its step (`gateway/purposes.py`, or the
`X-NarraTrace-Purpose` header our own code sends), outcome (ok, error, timeout,
unavailable), tokens, seconds, Blythe job and a fingerprint of its prompt (`prompt`, since
4 Dec 2026: the same call sent again has the same one). Every call is recorded in the
gateway's `usage.jsonl`, failed ones too (since 29 Nov 2026), but never its prompt or answer.

### WeKnora's calls are never given up (4 Dec 2026)

Calls made with a gateway key (WeKnora's) don't wait an hour. If no model job is running
for `unavailable_seconds` (90) while a call waits, or it has waited `patient_seconds` (20
minutes) in all, or the job on Blythe fails, the gateway answers **503** with the code
`narratrace_model_unavailable` and `Retry-After: 60`. Our WeKnora build
(`server/weknora-app`) then sends the call again later without using up a retry, for as long
as it takes, so no work is dropped while a GPU is awaited. Those calls are shared: a call
sent again while the first is still with the job, or within 3 hours of its answer, gets that
answer instead of a second place in the job's queue, so the GPU never does the same work
twice. Calls made with a Windmill token (our own scripts) are never shared and still wait
up to `timeout_seconds` (an hour), as before. All these are settings (`GATEWAY_<NAME>` in
`.env`).

## What to expect

- **The first call after a quiet spell waits for a GPU and for the model to load**: about 3
  minutes when Blythe is quiet, longer when its queue is busy. The helper waits up to an hour.
  Your job then stays up while calls keep coming, and stops after 30 minutes with nothing to
  do, so it doesn't hold a shared GPU.
- **After that, each call adds about a second** to the model's own time: the files go
  through your held-open login, and the job checks its inbox twice a second.
- **Calls arriving together are answered together.** Calls within 0.1 s of each other go to
  the GPU as one batch, so many calls at once (e.g. from a thread pool) is the fast way.
- **Each person has their own job.** Two people working at once use two GPUs, each on their
  own account.

## How it works

- `app.py`: the web app. The API key is a Windmill token; the gateway asks Windmill who it
  belongs to, then reads that person's own Blythe variables with the same token (Windmill
  only lets a token read its owner's variables). It only ever acts as the token's owner.
- `keys.py`: gateway keys (`ntk_<user>_<signature>`), the API key of each person's WeKnora
  entry (1 Dec 2026, so nobody has to make a Windmill token for WeKnora). `POST /keys`,
  called with your own Windmill token (the O2 pipeline does it at every build), returns
  yours and stores an encrypted copy of your Blythe variables, which calls made with the key
  use. The secret behind the keys is made once, in the gateway's volume
  (`/data/keys/secret`); deleting it and restarting the gateway cancels every key, and the
  next build of each person makes a new one.
- `sessions.py`: one session per person: their Blythe login (one 2FA code, kept open with
  keep-alives), their `llm_serve` job, batching, and reading the job's `events.log`. A job
  that ends with calls waiting (time limit, cancelled) is replaced and the calls sent again.
  The job is remembered in the volume (`/data/sessions/<user>__<model>.json`), so a restarted
  gateway picks up the job it had instead of submitting another, and before submitting a job
  the session cancels any earlier job of its own that SLURM still lists (12 Dec 2026: see
  "One job per person" below).
- `openai_format.py`: OpenAI requests to `llm_serve` prompts and back, including reading
  Qwen's `<tool_call>` blocks.
- The job is narratrace-slurm's `llm_serve` (its README); the Blythe commands are the fixed
  ones in `f/dhr/blythe.py`. Usage is recorded in the `llm-gateway-data` volume.

It runs as the `llm-gateway` service in `compose.yaml`, reachable only inside the server
(`http://llm-gateway:8000/v1` from Windmill scripts, `127.0.0.1:8100` on the server for
tunnels). It is never put on the public website. After merging a change, update the
server with `sudo /opt/dhr/server/update.sh`, which rebuilds the image.

Settings can be changed with environment variables on the service, e.g.
`GATEWAY_IDLE_MINUTES=45` or `GATEWAY_DEFAULT_MODEL=qwen-27b-bf16-graphs` (every field of `Settings`
in `sessions.py`, as `GATEWAY_<NAME>`).

## Models

The gateway's models are listed once, in `MODELS` in `sessions.py`, by key. Since 1 Dec 2026
there is one; the others gave significantly worse wikis and were removed (Rowan). A call
chooses a model with OpenAI's `model` field: its key, its Hugging Face name, or `default`
(`GATEWAY_DEFAULT_MODEL`, set in `.env`; `qwen-27b-bf16-graphs` unless changed). `GET
/v1/models` lists them with what a WeKnora entry needs (label, context window, concurrency).

| Key | Model | GPUs | Prompt limit | At once |
| --- | --- | --- | --- | --- |
| `qwen-27b-bf16-graphs` (default) | Qwen/Qwen3.8-27B, full precision, CUDA graphs | 2 | 131,072 | 64 |

It uses the settings of the first two-GPU test job that worked (1389794, 25 Nov 2026): NCCL
for every all-reduce, no direct GPU-to-GPU copies (the job file sets that), and a 20-second
check that the GPUs can talk before the model loads. It keeps CUDA graphs (no
`enforce_eager`), so it is fast per token but takes a few more minutes to start (compiled
again in every job). Loading takes about 5 minutes once a job has its GPUs.

**Removed models.** `qwen-27b-bf16` (the same without CUDA graphs) and `qwen-27b-fp8`
(8-bit on one L40, 32,768-token window) are no longer run. Calls naming them, or the FP8
model's Hugging Face name, get `qwen-27b-bf16-graphs` instead (`RETIRED` in `sessions.py`,
also listed as `retired` by `GET /v1/models`), so wikis built on them and an old
`GATEWAY_DEFAULT_MODEL` in `.env` keep working.

## Claude models (19 Dec 2026)

Three more entries in `MODELS` send calls to Anthropic's API instead of a Blythe job
(`gateway/claude.py`). A wiki build picks one in the O2 flow's `model` choice; WeKnora and
the team's scripts call them through the gateway exactly as they call Qwen.

| Key | US$ per million tokens (in / out) | Prompt limit | At once |
| --- | --- | --- | --- |
| `claude-opus-5-5` | 4 / 20 | 1,000,000 | 16 |
| `claude-sonnet-5-5` | 2 / 10 | 1,000,000 | 16 |
| `claude-haiku-5-5` | 0.10 / 0.50 (0.50 / 2.50 over 100,000 prompt tokens) | 1,000,000 | 16 |

**Setting up.** Put the team's key in the server's `.env` and rebuild the gateway:

    ANTHROPIC_API_KEY=sk-ant-...        # in /opt/dhr/.env
    sudo /opt/dhr/server/update.sh

Without a key the Claude models say so (`GET /status?model=claude-opus-5-5`, and a build's
`wait_for_model` step stops with that reason). The Qwen model is unaffected either way.

**What differs from Qwen.**

- No waiting for GPUs: `POST /start` and `GET /status` report the model `answering` at once.
- Every call is paid for from the key's credit. Each call records its estimated cost
  (`cost_usd` in `GET /calls`, from the prices in `MODELS`), and `GET /usage` adds them up.
  The Claude Console shows the exact figure.
- Claude thinks before answering (adaptive thinking; `GATEWAY_CLAUDE_EFFORT`, default
  `medium`, sets how hard). Thinking counts against `max_tokens`, so the gateway adds
  `GATEWAY_CLAUDE_THINKING_TOKENS` (16,000) to each call's limit.
- Long repeated instructions are cached by the API (a cached prompt token costs about a
  twentieth of a new one). WeKnora's calls sent again are shared, as for Qwen, so a resent
  call isn't paid for twice.
- `temperature`, `top_p` and `seed` are ignored (current Claude models refuse them).
  `response_format` with a JSON schema uses Claude's structured outputs; a schema those can't
  take is asked for in words instead. `labels` requests are refused (Claude gives no label
  probabilities), so O1's template matching stays on Qwen.
- When the API can't answer (rate limit, overloaded, the credit used up, the key refused),
  WeKnora is told the model is unavailable, so it pauses and sends the calls again later;
  no work is dropped. Top up or fix the key and the build carries on.
- If Claude's safety checks decline a call, the API retries it on the model's fallback
  (server-side fallback); a call still declined fails like any other model error.

**Adding a model:** add an entry to `MODELS` (and its key to the O2 flow's `model` choices),
download it on Blythe with `slurm/jobs/setup_env.sbatch <Hugging Face name>` for each
person, merge and run `update.sh`. Nobody edits WeKnora: `f/dhr/O2/check_setup` makes each
person's WeKnora entry for a model the first time they build with it (`docs/weknora.md`).

## Waiting days for GPUs

A two-GPU job can wait in SLURM's queue for hours or days. Rather than holding one call open
that long, a flow asks the gateway to submit the job and then checks back:

- `POST /start?model=<key>`: submits your job for that model if there is none (or it has
  ended) and returns at once.
- `GET /status?model=<key>&refresh=true`: asks Blythe how it is doing: `job_state` (llm_serve's own state,
  empty while queued), `slurm` (e.g. `PENDING`, reason `Resources`) and `last_failure`.

`f/dhr/llm.py` has `gateway_start()` and `gateway_refresh()`; the O2 flow's `start_model` and
`wait_for_model` steps use them, sleeping between checks without holding a Windmill worker.

## One job per person (12 Dec 2026)

From 9 to 11 Dec the gateway was restarted 20 times: every few minutes `check_wiki` asked for
`/usage` and `/calls`, which read the whole of `usage.jsonl` (by then 260,000+ lines, most of
them "model unavailable" answers to WeKnora's resent calls) into memory, past the service's
512 MB. The gateway kept its Blythe job only in memory, so each restart forgot it and
submitted another. The forgotten jobs later got GPUs and answered, for hours, calls that
nobody collected, which pulled the account's fair share down, while the job the gateway was
waiting on sat at the back of the queue: the DHRC-100 build got no answers for three days.

Now:

- `usage.jsonl` is read a line at a time; `/usage` keeps running totals and reads only what
  was added since, and `/calls` keeps only the newest `limit` matches. `check_wiki` asks only
  for calls since the last one it copied.
- A waiting call keeps its prompt compressed, and the service may use 1 GB.
- The session's job is saved in `/data/sessions/` and picked up after a restart.
- Before submitting a new job, the session cancels (`scancel`) every earlier job it submitted
  that SLURM still lists, queued or running. So you should never see more than one
  `narratrace-serve` job per person and model from the gateway. If you do, cancel the older
  ones; the gateway carries on with the one it names in `GET /status`.
- Cancelling the gateway's current job while WeKnora still has calls waiting makes the gateway
  submit a new one straight away. To stop a build, use `f/dhr/O2/delete_wiki`.
