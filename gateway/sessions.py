"""One session per person: their own Blythe login, their own llm_serve job, and their calls.

A person's calls all go through one SSH login to Blythe (one 2FA code), held open with
keep-alives and made again if it drops. Calls arriving within batch_seconds of each other
go to the job as one request, so the GPU answers them together. While answers are awaited,
the session reads the job's events.log (one small command each check_seconds) and collects
each finished request.

The job is started when the first call arrives and stops by itself after idle_minutes with
nothing to do. If it has stopped or failed while calls were waiting (the time limit, a
cancelled job), the calls are sent again to a new job. A job that fails to start twice in a
row fails the calls waiting for it, with the job's own error.

WeKnora's calls are shared (4 Dec 2026, "work waiting for the model is never given up"): when
the model is unavailable the gateway tells WeKnora so (app.py, MODEL_UNAVAILABLE) and WeKnora
sends the same call again later. A call sent again while the first is still waiting here, or
answered meanwhile, gets that call's answer rather than a second place in the job's queue,
so hours of resending never make the GPU do the same work twice. Other callers' calls are
never shared (someone may ask the same thing twice on purpose).

The job is remembered on disk (12 Dec 2026). Problem: the session kept its job only in
memory, so each time the gateway restarted (20 times on 9-11 Dec, when reading its call
history ran it out of memory) it forgot the job and submitted another, leaving the old one in
SLURM's queue. The forgotten jobs later got GPUs and answered calls nobody collected, for
hours, which dragged the account's fair share down, while the job the gateway was waiting on
sat at the back of the queue; the DHRC-100 build got no answers for three days. Solution: the
session writes its job to state_file and picks it up again after a restart, and before
submitting a job it cancels every earlier job of its own that SLURM still lists, so a person
never has more than one job per model waiting or running.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import gzip
import hashlib
import json
import os
import secrets
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from .openai_format import RequestError


class GatewayError(RuntimeError):
    """Blythe or the job failed; becomes an HTTP 502."""


# The model the gateway runs, by key (Rowan, 26 Nov 2026: chosen per wiki build, and no
# model name fixed in WeKnora). A call names it by its key ("qwen-27b-bf16-graphs"), by its
# Hugging Face name, or as "default" (Settings.default_model). Each person gets one llm_serve
# job per model they use, started when first needed. To add a model: add an entry here (and
# to the O2 flow's "model" choices) and download it on Blythe (slurm/jobs/setup_env.sbatch
# <model>); f/dhr/O2/check_setup then switches each person's WeKnora entry to it.
#
# label and context_window go into WeKnora's model entry; concurrency is its background
# concurrency limit (as many calls as the job works on at once).
#
# Fix note (1 Dec 2026). Problem: the gateway offered three models, and two of them
# (qwen-27b-bf16 without CUDA graphs, qwen-27b-fp8) gave significantly worse results than
# qwen-27b-bf16-graphs, which now runs reliably on Blythe. Why it matters: a build could
# still pick a worse model, and the default was one of them. Solution: only
# qwen-27b-bf16-graphs is left, and it is the default. Names of the removed models are kept
# in RETIRED and lead to it, so wikis built on them (their WeKnora entries, wiki.instances.model)
# and an old GATEWAY_DEFAULT_MODEL in .env still work.
MODELS = {
    # Full precision, split over two L40s, with CUDA graphs and torch.compile (no
    # enforce_eager; compiled again in every job, so a few more minutes to start). NCCL for
    # every all-reduce. The two cards hold about 275,000 tokens between all prompts in flight.
    "qwen-27b-bf16-graphs": {
        "label": "Qwen3.8 27B BF16 graphs",
        "model": "Qwen/Qwen3.8-27B",
        "max_model_len": 131072,
        "max_num_seqs": 64,
        "gpu_memory_utilization": 0.85,
        "gpus": 2,
        "mem_gb": 120,
        "engine": {"tensor_parallel_size": 2, "disable_custom_all_reduce": True},
    },
    # Claude through Anthropic's API (19 Dec 2026, Rowan: "add the option for claude API
    # alongside the other models"). No Blythe job: calls go straight to the API with the team's
    # key (ANTHROPIC_API_KEY on the gateway service), so they are answered at once, but every
    # token is paid for (prices below, US$ per million tokens, used for the cost each call
    # records). gateway/claude.py does the work. max_num_seqs is WeKnora's concurrency limit
    # for the entry; the API's own rate limits (by account tier) still apply, and the gateway
    # waits and retries when it hits them.
    "claude-opus-5-5": {
        "label": "Claude Opus 5.5 (API)",
        "model": "claude-opus-5-5",
        "provider": "claude",
        "max_model_len": 1_000_000,
        "max_num_seqs": 16,
        "gpus": 0,
        "prices": {"input": 4.0, "output": 20.0, "cache_read": 0.20, "cache_write": 5.0},
    },
    "claude-sonnet-5-5": {
        "label": "Claude Sonnet 5.5 (API)",
        "model": "claude-sonnet-5-5",
        "provider": "claude",
        "max_model_len": 1_000_000,
        "max_num_seqs": 16,
        "gpus": 0,
        "prices": {"input": 2.0, "output": 10.0, "cache_read": 0.10, "cache_write": 2.5},
    },
    "claude-haiku-5-5": {
        "label": "Claude Haiku 5.5 (API)",
        "model": "claude-haiku-5-5",
        "provider": "claude",
        "max_model_len": 1_000_000,
        "max_num_seqs": 16,
        "gpus": 0,
        # Prompts over 100,000 tokens cost more (long_*).
        "prices": {
            "input": 0.10,
            "output": 0.50,
            "cache_read": 0.01,
            "cache_write": 0.125,
            "long_above": 100_000,
            "long_input": 0.50,
            "long_output": 2.50,
        },
    },
}
# Models the gateway no longer runs (1 Dec 2026), and the one a call naming them now gets.
RETIRED = {
    "qwen-27b-bf16": "qwen-27b-bf16-graphs",  # the same without CUDA graphs (enforce_eager)
    "qwen-27b-fp8": "qwen-27b-bf16-graphs",  # 8-bit on one L40, 32,768-token window
    "Qwen/Qwen3.8-27B-FP8": "qwen-27b-bf16-graphs",  # its Hugging Face name (builds before 26 Nov)
}
DEFAULT_NAMES = (None, "", "default")


def describe(key: str) -> dict:
    """What /v1/models says of a model: everything a WeKnora entry needs."""
    m = MODELS[key]
    return {
        "id": key,
        "object": "model",
        "owned_by": "narratrace",
        "label": m["label"],
        "model": m["model"],
        "context_window": m["max_model_len"],
        "concurrency": m["max_num_seqs"],
        "gpus": m["gpus"] if is_api(key) else (m["gpus"] or 1),
        "provider": m.get("provider", "blythe"),  # "claude": Anthropic's API, no Blythe job
    }


def is_api(key: str) -> bool:
    """Whether a model is answered by an outside API (Claude) rather than a job on Blythe."""
    return MODELS[key].get("provider") == "claude"


@dataclasses.dataclass
class Settings:
    default_model: str = "qwen-27b-bf16-graphs"  # what calls naming no model (or "default") get
    idle_minutes: int = 30  # the job stops after this long with nothing to do
    # The job's SLURM time limit. 24 h, not 8 (16 Dec 2026): each time a job reached its limit
    # the next one had to queue again, and with the team's low fair share that wait was 20 h
    # (15 Dec). The job still stops after idle_minutes with nothing to do, so a longer limit
    # costs no GPU time. 24 h is the most llm_serve.sbatch asks for.
    hours: int = 24
    job_poll_seconds: float = 0.5  # how often the job looks in its inbox
    batch_seconds: float = 0.1  # calls this close together are sent as one request
    max_batch: int = 256
    check_seconds: float = 0.5  # how often the session reads events.log while waiting
    slurm_check_seconds: float = 120  # how often to ask SLURM whether the job is still there
    login_idle_seconds: float = 1800  # close the Blythe login after this long unused
    timeout_seconds: float = 3600  # a call waits this long at most (a cold start queues)
    # WeKnora's calls (made with a gateway key) instead hear "model unavailable" after
    # unavailable_seconds with no job running, or patient_seconds in all, well inside
    # WeKnora's own 30-minute task limit, and are sent again by WeKnora (4 Dec 2026).
    unavailable_seconds: float = 90
    patient_seconds: float = 1200
    answer_cache_seconds: float = 3 * 3600  # how long a shared call's answer is kept
    answer_cache_size: int = 5000  # answers can be long: this bounds the memory used
    max_failed_starts: int = 2
    max_errors: int = 3  # Blythe errors in a row before waiting calls are failed
    # Claude models (gateway/claude.py). effort: how hard Claude thinks (low, medium, high,
    # xhigh, max; more effort = better answers but more tokens paid for). thinking_tokens is
    # added to each call's max_tokens, since Claude's thinking counts against it. concurrency:
    # calls sent to the API at once per person and model. max_retries: the SDK's retries of a
    # rate-limited or overloaded call, with its own back-off.
    claude_effort: str = "medium"
    claude_thinking_tokens: int = 16000
    claude_concurrency: int = 16
    claude_max_retries: int = 8

    def __post_init__(self):
        # An .env still naming a removed model (e.g. GATEWAY_DEFAULT_MODEL=qwen-27b-bf16) gets
        # its replacement, rather than the gateway refusing to start.
        self.default_model = RETIRED.get(self.default_model, self.default_model)
        if self.default_model not in MODELS:
            raise ValueError(
                f"GATEWAY_DEFAULT_MODEL must be one of {sorted(MODELS)}, not {self.default_model!r}"
            )

    def resolve(self, name: str | None) -> str | None:
        """The key of the model a call names (its key, its Hugging Face name or "default");
        None if the gateway doesn't serve it. A Hugging Face name served by several entries
        means the default if that is one of them, else the first."""
        if name in DEFAULT_NAMES:
            return self.default_model
        if name in MODELS:
            return name
        if name in RETIRED:
            return RETIRED[name]
        matching = [k for k, m in MODELS.items() if m["model"] == name]
        if self.default_model in matching:
            return self.default_model
        return matching[0] if matching else None

    def job_resources(self, key: str) -> dict:
        """start_server's gpus and mem_gb (None: the job file's own)."""
        return {"gpus": MODELS[key]["gpus"], "mem_gb": MODELS[key]["mem_gb"]}

    def server_request(self, key: str) -> dict:
        """input/request.json for a person's llm_serve job running model `key`."""
        m = MODELS[key]
        request = {
            "model": m["model"],
            "max_model_len": m["max_model_len"],
            "top_logprobs": 20,
            "chunk_size": 64,
            "gpu_memory_utilization": m["gpu_memory_utilization"],
            "max_num_seqs": m["max_num_seqs"],
            "seed": 0,
            "idle_minutes": self.idle_minutes,
            "poll_seconds": self.job_poll_seconds,
            "purpose": "gateway",
        }
        if m["engine"]:
            request["engine"] = dict(m["engine"])
        return request


class Call:
    """One call waiting for the model. The prompt is kept compressed (12 Dec 2026): thousands
    of WeKnora calls can wait for a GPU at once, each with a prompt of up to 300,000
    characters, and kept as they came they used up the gateway's memory. Each call is itself,
    even with the same prompt."""

    __slots__ = ("_data", "future")

    def __init__(self, prompt: dict, future: concurrent.futures.Future):
        text = json.dumps(prompt, ensure_ascii=False, separators=(",", ":"))
        self._data = gzip.compress(text.encode(), compresslevel=1, mtime=0)
        self.future = future

    @property
    def prompt(self) -> dict:
        return json.loads(gzip.decompress(self._data))


def prompt_key(prompt: dict) -> str:
    """A short fingerprint of a prompt: the same call sent again has the same key. Recorded
    with each call (never the prompt itself), so a build can tell a call sent again and
    answered from one never answered."""
    text = json.dumps(prompt, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def log(user: str, message: str) -> None:
    print(f"{datetime.now(timezone.utc):%H:%M:%S} [{user}] {message}", flush=True)


class Session:
    """connect() returns a connected Blythe login for this person (blythe.Blythe)."""

    def __init__(
        self,
        user: str,
        connect,
        settings: Settings,
        model: str = "",
        clock=time.monotonic,
        state_file: Path | None = None,
    ):
        self.user, self.connect, self.settings, self.clock = user, connect, settings, clock
        self.state_file = state_file  # where the job is remembered across restarts
        self.model = model or settings.default_model  # the key in MODELS this job runs
        self.cond = threading.Condition()
        self.queue: list[Call] = []
        self.sent: dict[str, list[Call]] = {}
        self.blythe = None
        self.run_id: str | None = None
        self.slurm_job_id: str | None = None
        self.offset = 0
        self.state: str | None = None
        self.last_used = clock()
        self.last_slurm_check = clock()
        self.failed_starts = 0
        self.errors = 0
        self.thread: threading.Thread | None = None
        self.stopped = False
        self.refreshes: list[tuple[bool, concurrent.futures.Future]] = []  # (start?, reply)
        self.slurm: dict = {}  # what SLURM last said about the job (state, reason)
        self.last_failure: str | None = None  # why the last job failed, if it did
        self.shared: dict[str, Call] = {}  # prompt key -> a shared call still waiting
        self.answers: dict[str, tuple[float, dict]] = {}  # prompt key -> (when, answer)
        # SLURM jobs this session submitted that may still be queued or running, other than
        # its current one: cancelled before the next job is submitted.
        self.earlier_jobs: list[str] = []
        self._load()

    # --- the job remembered on disk (see the top of this file)

    def _load(self) -> None:
        if self.state_file is None or not self.state_file.exists():
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            log(self.user, f"Couldn't read {self.state_file.name}: {error}")
            return
        self.run_id = saved.get("run_id")
        self.slurm_job_id = saved.get("slurm_job_id")
        self.offset = int(saved.get("offset") or 0)
        self.state = saved.get("state")
        self.earlier_jobs = [str(j) for j in saved.get("earlier_jobs") or []]
        if self.run_id:
            log(
                self.user,
                f"Picked up {self.run_id} (SLURM job {self.slurm_job_id}, {self.state}) from"
                " before the gateway restarted",
            )

    def _save(self) -> None:
        if self.state_file is None:
            return
        saved = {
            "user": self.user,
            "model": self.model,
            "run_id": self.run_id,
            "slurm_job_id": self.slurm_job_id,
            "offset": self.offset,
            "state": self.state,
            "earlier_jobs": self.earlier_jobs,
        }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            part = self.state_file.with_suffix(".part")
            part.write_text(json.dumps(saved), encoding="utf-8")
            os.replace(part, self.state_file)
        except OSError as error:
            log(self.user, f"Couldn't save {self.state_file.name}: {error}")

    def _forget_job(self) -> None:
        """The current job has ended (or is being replaced): no current job any more."""
        if self.slurm_job_id and self.slurm_job_id not in self.earlier_jobs:
            self.earlier_jobs.append(self.slurm_job_id)
        self.run_id, self.slurm_job_id, self.state = None, None, None
        self._save()

    def _cancel_earlier_jobs(self, b) -> None:
        """Cancels this session's earlier jobs that SLURM still lists (queued or running):
        nothing collects their answers. A job SLURM reports finished is dropped from the list."""
        if self.slurm_job_id and self.slurm_job_id not in self.earlier_jobs:
            self.earlier_jobs.append(self.slurm_job_id)
        left = []
        for job_id in self.earlier_jobs:
            try:
                if b.job_state(job_id).get("finished"):
                    continue
                b.cancel(job_id)
                log(self.user, f"Cancelled SLURM job {job_id}: replaced by a new job")
            except Exception as error:  # noqa: BLE001 - kept, and tried again next time
                log(self.user, f"Couldn't cancel SLURM job {job_id}: {error}")
                left.append(job_id)
        self.earlier_jobs = left[-20:]

    # --- what the web app calls

    def submit(self, prompt: dict, share: bool = False) -> concurrent.futures.Future:
        """Queues a call; its future gets the job's answer. share: the same prompt sent
        again while this one waits, or within answer_cache_seconds of its answer, gets this
        call's answer (WeKnora's calls; see the top of this file)."""
        future: concurrent.futures.Future = concurrent.futures.Future()
        key = prompt_key(prompt) if share else None
        with self.cond:
            if key is not None:
                kept = self.answers.get(key)
                if kept and self.clock() - kept[0] <= self.settings.answer_cache_seconds:
                    future.set_result(kept[1])
                    return future
                waiting = self.shared.get(key)
                if waiting is not None and not waiting.future.done():
                    self.last_used = self.clock()
                    return waiting.future
                call = Call(prompt, future)
                self.shared[key] = call
                future.add_done_callback(lambda f, key=key, call=call: self._settled(key, call))
            self.queue.append(Call(prompt, future) if key is None else call)
            self.last_used = self.clock()
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, daemon=True)
                self.thread.start()
            self.cond.notify()
        return future

    def refresh(self, start: bool, timeout: float = 120) -> dict:
        """Asks Blythe how the job is doing and returns status(). start: also submit a job if
        there is none (or it has ended), without waiting for SLURM to give it GPUs. This is how
        a flow waits for days in the SLURM queue: it starts the job once, then checks back now
        and then, instead of holding one call open (26 Nov 2026)."""
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self.cond:
            self.refreshes.append((start, future))
            self.last_used = self.clock()
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, daemon=True)
                self.thread.start()
            self.cond.notify()
        return future.result(timeout=timeout)

    def _settled(self, key: str, call: Call) -> None:
        """A shared call has its outcome: keep a good answer for a while, forget the rest."""
        with self.cond:
            if self.shared.get(key) is call:
                del self.shared[key]
            future = call.future
            if future.cancelled() or future.exception() is not None:
                return
            result = future.result()
            if result.get("error"):
                return
            self.answers[key] = (self.clock(), result)
            if len(self.answers) > self.settings.answer_cache_size:
                cutoff = self.clock() - self.settings.answer_cache_seconds
                self.answers = {k: v for k, v in self.answers.items() if v[0] >= cutoff}
                while len(self.answers) > self.settings.answer_cache_size:
                    self.answers.pop(next(iter(self.answers)))

    def running(self) -> bool:
        """Whether the job is up and taking calls (not queued in SLURM, not ended)."""
        with self.cond:
            return self.run_id is not None and self.state in ("waiting", "answering")

    def status(self) -> dict:
        with self.cond:
            return {
                "user": self.user,
                "model": self.model,
                "run_id": self.run_id,
                "slurm_job_id": self.slurm_job_id,
                "job_state": self.state,
                "calls_waiting_to_send": len(self.queue),
                "calls_with_the_job": sum(len(calls) for calls in self.sent.values()),
                "logged_in": bool(self.blythe is not None and self.blythe.alive()),
                "slurm": dict(self.slurm),
                "last_failure": self.last_failure,
            }

    def close(self) -> None:
        with self.cond:
            self.stopped = True
            self.cond.notify()
        if self.blythe is not None:
            self.blythe.close()

    # --- the session's own thread: all Blythe work happens here, one thing at a time

    def _loop(self) -> None:
        while True:
            with self.cond:
                while not self.queue and not self.sent and not self.refreshes and not self.stopped:
                    if not self.cond.wait(timeout=60):
                        self._close_if_idle()
                if self.stopped:
                    return
                refreshes, self.refreshes = self.refreshes, []
            if refreshes:
                self._refresh(refreshes)
                continue
            with self.cond:
                if self.queue and not self.sent:
                    # gather calls arriving together into one request: wait out the whole
                    # window (each new call wakes this wait, so keep waiting until it ends)
                    deadline = time.monotonic() + self.settings.batch_seconds
                    while len(self.queue) < self.settings.max_batch and not self.stopped:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.cond.wait(timeout=remaining)
                batch = [c for c in self.queue if not c.future.cancelled()]
                batch = batch[: self.settings.max_batch]
                self.queue = [c for c in self.queue if c not in batch and not c.future.cancelled()]
            try:
                if batch:
                    self._send(batch)
                if self.sent:
                    self._check()
                self.errors = 0
            except Exception as error:  # noqa: BLE001 - kept going: the next round retries
                self._trouble(error, batch)
            if self.sent and not self.queue:
                time.sleep(self.settings.check_seconds)

    def _refresh(self, refreshes: list) -> None:
        try:
            b = self._login()
            if self.run_id is not None:
                if self.sent:
                    self._check()  # also delivers answers
                else:
                    seen = b.events(self.run_id, self.offset)
                    self.offset = seen["offset"]
                    self.state = (seen["status"] or {}).get("state") or self.state
                    if self.state == "failed":
                        self.last_failure = (seen["status"] or {}).get("error") or "it failed"
                if self.run_id is not None and self.state not in ("waiting", "answering"):
                    self.slurm = b.job_state(self.slurm_job_id) if self.slurm_job_id else {}
                    self.last_slurm_check = self.clock()
                    if self.state in ("stopped", "failed") or self.slurm.get("finished"):
                        log(self.user, f"{self.run_id} has ended ({self.state}, {self.slurm})")
                        if not self.sent:
                            self._forget_job()
            if any(start for start, _ in refreshes) and self.run_id is None:
                self._start_server(b)
                self.slurm = {"state": "PENDING", "reason": "just submitted"}
            if self.state in ("waiting", "answering"):
                self.slurm, self.last_failure = {"state": "RUNNING"}, None
            self.errors = 0
        except Exception as error:  # noqa: BLE001 - reported to the caller
            log(self.user, f"refresh failed: {error}\n{traceback.format_exc(limit=3)}")
            if self.blythe is not None:
                self.blythe.close()
            self.blythe = None
            for _, future in refreshes:
                future.set_exception(GatewayError(f"couldn't ask Blythe: {error}"))
            return
        reply = self.status()
        for _, future in refreshes:
            future.set_result(reply)

    def _trouble(self, error: Exception, batch: list[Call]) -> None:
        self.errors += 1
        log(self.user, f"Blythe error {self.errors}: {error}\n{traceback.format_exc(limit=3)}")
        if self.blythe is not None:
            self.blythe.close()
        self.blythe = None
        unsent = [c for c in batch if not any(c in calls for calls in self.sent.values())]
        with self.cond:
            self.queue[:0] = unsent  # try them again next round
        if self.errors >= self.settings.max_errors:
            self._fail_everything(GatewayError(f"Blythe kept failing: {error}"))
            self.errors = 0
        else:
            time.sleep(min(30, 2**self.errors))

    def _fail_everything(self, error: Exception) -> None:
        with self.cond:
            calls = self.queue + [c for calls in self.sent.values() for c in calls]
            self.queue, self.sent = [], {}
        for call in calls:
            if not call.future.done():
                call.future.set_exception(error)

    def _close_if_idle(self) -> None:
        if (
            self.blythe is not None
            and self.clock() - self.last_used > self.settings.login_idle_seconds
        ):
            log(self.user, "Closing the Blythe login: unused for a while")
            self.blythe.close()
            self.blythe = None

    def _login(self):
        if self.blythe is None or not self.blythe.alive():
            log(self.user, "Logging in to Blythe")
            self.blythe = self.connect()
        return self.blythe

    def _start_server(self, b) -> None:
        self._cancel_earlier_jobs(b)
        run_id = f"gw-{stamp()}-{secrets.token_hex(2)}"
        submitted = b.start_server(
            run_id,
            self.settings.server_request(self.model),
            self.settings.hours,
            **self.settings.job_resources(self.model),
        )
        self.run_id, self.slurm_job_id = run_id, submitted["slurm_job_id"]
        self.offset, self.state = 0, "submitted"
        self.last_slurm_check = self.clock()
        self._save()
        log(
            self.user,
            f"Started llm_serve ({self.model}) as SLURM job {self.slurm_job_id} in {run_id}",
        )

    def _send(self, batch: list[Call]) -> None:
        b = self._login()
        if self.run_id is None:
            self._start_server(b)
        request_id = f"c{stamp()}-{secrets.token_hex(3)}"
        prompts = [{**call.prompt, "id": f"p{n}"} for n, call in enumerate(batch)]
        data = "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in prompts)
        try:
            b.add_request(self.run_id, request_id, gzip.compress(data.encode(), mtime=0))
        except Exception as error:
            if "stopped or been asked to stop" not in str(error):
                raise
            log(self.user, f"{self.run_id} has stopped; starting a new job")
            # Calls sent to the old job are only collected from the current one: send them
            # again to the new job, or they (and every call sharing them) would wait forever.
            with self.cond:
                earlier = [c for calls in self.sent.values() for c in calls]
                self.sent = {}
                self.queue[:0] = [c for c in earlier if not c.future.done()]
            self._forget_job()
            self._start_server(b)
            b.add_request(self.run_id, request_id, gzip.compress(data.encode(), mtime=0))
        with self.cond:
            self.sent[request_id] = batch
        log(self.user, f"Sent {len(batch)} call(s) as {request_id}")

    def _check(self) -> None:
        b = self._login()
        seen = b.events(self.run_id, self.offset)
        before = (self.offset, self.state)
        self.offset = seen["offset"]
        status = seen["status"] or {}
        self.state = status.get("state") or self.state
        if (self.offset, self.state) != before:
            self._save()
        for event in seen["events"]:
            with self.cond:
                calls = self.sent.pop(event.get("request"), None)
            if calls:
                self._deliver(b, event["request"], calls)
        if self.state == "waiting" or self.state == "answering":
            self.failed_starts = 0
        dead = self.state in ("stopped", "failed")
        if not dead and self.clock() - self.last_slurm_check > self.settings.slurm_check_seconds:
            self.last_slurm_check = self.clock()
            dead = bool(self.slurm_job_id) and b.job_state(self.slurm_job_id)["finished"]
        if dead and self.sent:
            self._job_ended(status)

    def _deliver(self, b, request_id: str, calls: list[Call]) -> None:
        got = b.collect(self.run_id, request_id)
        if got["state"] == "refused":
            error = RequestError((got.get("error") or {}).get("error") or "refused by the job")
            for call in calls:
                if not call.future.done():  # a call that timed out was cancelled
                    call.future.set_exception(error)
            return
        if got["state"] != "answered":
            raise GatewayError(f"{request_id} was reported done but isn't answered")
        lines = gzip.decompress(got["results"]).decode().splitlines()
        by_id = {r["id"]: r for r in map(json.loads, filter(None, lines))}
        for n, call in enumerate(calls):
            result = by_id.get(f"p{n}")
            if call.future.done():
                continue
            if result is None:
                call.future.set_exception(GatewayError("the job gave no answer for this call"))
            else:
                call.future.set_result({**result, "run_id": self.run_id})

    def _job_ended(self, status: dict) -> None:
        """The job stopped or failed with calls still waiting: send them to a new one."""
        failed = self.state == "failed"
        self.failed_starts = self.failed_starts + 1 if failed else 0
        reason = status.get("error") or status.get("reason") or "it ended"
        log(self.user, f"{self.run_id} ended ({reason}) with calls waiting")
        with self.cond:
            waiting = [c for calls in self.sent.values() for c in calls]
            self.sent = {}
        self._forget_job()
        if self.failed_starts >= self.settings.max_failed_starts:
            self.failed_starts = 0
            for call in waiting:
                if not call.future.done():
                    call.future.set_exception(GatewayError(f"the model job failed: {reason}"))
            return
        with self.cond:
            self.queue[:0] = [c for c in waiting if not c.future.done()]
