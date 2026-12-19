"""Claude models through Anthropic's API (19 Dec 2026).

Rowan had free Claude API credit and asked for Claude "alongside the other models". A Claude
model is an entry in MODELS (sessions.py) with provider "claude". Everything else stays the
same: a wiki build picks it in the O2 flow's "model" choice, WeKnora and the team's scripts
call the gateway exactly as for Qwen, and every call is recorded in usage.jsonl.

What differs from a Blythe model:
- No job and no wait for GPUs: ClaudeSession has Session's methods (submit, refresh, running,
  status), but it is "answering" as soon as the gateway has an API key (ANTHROPIC_API_KEY on
  the llm-gateway service, in the server's .env).
- Calls cost money. Each one records its estimated cost (cost_usd, from the prices in MODELS),
  and GET /usage adds them up, so the team can see how much credit is left.
- When the API can't answer (rate limited, overloaded, out of credit, the key refused), the
  call fails with GatewayError, which WeKnora hears as "model unavailable": it pauses and sends
  the call again later (server/weknora-app/narratrace.patch), so no work is dropped.
- WeKnora's calls are shared as for Blythe (sessions.py): a call sent again while the first is
  still waiting, or soon after it was answered, gets that answer, so it isn't paid for twice.

The gateway speaks OpenAI's format (openai_format.py turns a request into an llm_serve
prompt); this file turns that prompt into a Claude Messages API request and Claude's answer
back into an llm_serve-style result, so app.py handles both kinds of model the same way.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import threading
import time

import anthropic

from .openai_format import RequestError
from .sessions import MODELS, GatewayError, Settings, log, prompt_key

RUN_ID = "claude-api"  # stands in for a Blythe run id in the status and the call records
# Refusals: if Claude's safety checks decline a call, the API runs it again on the model's
# own fallback (server-side fallback, beta). On a model without one it simply stays declined.
BETAS = ["server-side-fallback-2026-07-01"]
JSON_ONLY = "Reply with one JSON object and nothing else: no explanation, no code fences."
TOOL_ID = re.compile(r"[^A-Za-z0-9_-]")
MAX_OUTPUT_TOKENS = 128_000


def api_key() -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY") or None


# --- an llm_serve prompt -> a Messages API request -------------------------------------------


def _strict(schema):
    """A JSON schema as Claude's structured outputs need it: every object closed to properties
    it doesn't list (additionalProperties false), unless the schema says otherwise."""
    if isinstance(schema, list):
        return [_strict(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _strict(v) for k, v in schema.items()}
    if (out.get("type") == "object" or "properties" in out) and "additionalProperties" not in out:
        out["additionalProperties"] = False
    return out


def _tool_id(raw: str) -> str:
    return TOOL_ID.sub("_", raw or "") or "call"


def _turns(messages: list[dict]) -> tuple[str, list[dict]]:
    """(system text, Claude messages) from OpenAI-style messages. System messages become the
    system prompt; tool calls and their results become tool_use / tool_result blocks; turns of
    the same role in a row are joined, as Claude expects."""
    system, turns = [], []

    def add(role: str, block: dict) -> None:
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].append(block)
        else:
            turns.append({"role": role, "content": [block]})

    for message in messages:
        role, content = message["role"], message.get("content")
        if role == "system":
            if content:
                system.append(content)
        elif role == "user":
            if content:
                add("user", {"type": "text", "text": content})
        elif role == "assistant":
            if content:
                add("assistant", {"type": "text", "text": content})
            for call in message.get("tool_calls") or []:
                try:
                    arguments = json.loads(call["function"].get("arguments") or "{}")
                except ValueError:
                    arguments = {}
                add(
                    "assistant",
                    {
                        "type": "tool_use",
                        "id": _tool_id(call.get("id")),
                        "name": call["function"]["name"],
                        "input": arguments if isinstance(arguments, dict) else {},
                    },
                )
        elif role == "tool":
            add(
                "user",
                {
                    "type": "tool_result",
                    "tool_use_id": _tool_id(message.get("tool_call_id")),
                    "content": content or "",
                },
            )
    if not turns and system:  # only instructions: send them as the question
        return "", [{"role": "user", "content": [{"type": "text", "text": "\n\n".join(system)}]}]
    if not turns:
        raise RequestError("messages need some text for Claude to answer")
    if turns[0]["role"] != "user":
        turns.insert(0, {"role": "user", "content": [{"type": "text", "text": "Continue."}]})
    if turns[-1]["role"] != "user":
        raise RequestError(
            "the last message is the assistant's (a prefill), which Claude models don't accept:"
            " end with a user or tool message"
        )
    return "\n\n".join(system), turns


def to_request(prompt: dict, key: str, settings: Settings, structured: bool = True) -> dict:
    """The Messages API request (keyword arguments) for one llm_serve prompt. structured=False
    asks for JSON in words instead of with structured outputs (for a schema the API refuses)."""
    if "labels" in prompt:
        raise RequestError(
            "labels requests need each label's probability, which Claude models don't give:"
            " use a Qwen model for them"
        )
    generate = prompt.get("generate") or {}
    system, messages = _turns(prompt["messages"])
    output_config: dict = {"effort": settings.claude_effort}
    schema = generate.get("json_schema")
    if schema is not None:
        if structured and schema != {"type": "object"}:
            output_config["format"] = {"type": "json_schema", "schema": _strict(schema)}
        else:  # response_format json_object, or a schema structured outputs can't take
            rule = JSON_ONLY
            if schema != {"type": "object"}:
                rule += " It must match this JSON schema:\n" + json.dumps(schema)
            system = f"{system}\n\n{rule}" if system else rule
    # Claude's thinking counts against max_tokens: give it room on top of the answer's limit.
    max_tokens = min(
        MAX_OUTPUT_TOKENS, int(generate.get("max_tokens") or 1024) + settings.claude_thinking_tokens
    )
    request: dict = {
        "model": MODELS[key]["model"],
        "max_tokens": max_tokens,
        "messages": messages,
        "thinking": {
            "type": "adaptive",
            # summarized: a readable summary comes back (message.reasoning_content)
            "display": "summarized" if generate.get("thinking") else "omitted",
        },
        "output_config": output_config,
        # WeKnora's calls repeat long instructions: cache the prompt so repeats cost a tenth.
        "cache_control": {"type": "ephemeral"},
        "betas": BETAS,
        "fallbacks": "default",
    }
    if system:
        request["system"] = system
    # temperature, top_p and seed aren't accepted by current Claude models: left out. Stop
    # sequences made only of spaces or newlines are refused by the API: left out too.
    stop = [s for s in generate.get("stop") or [] if s.strip()]
    if stop:
        request["stop_sequences"] = stop
    if prompt.get("tools"):
        request["tools"] = [
            {
                "name": tool["function"]["name"],
                "description": tool["function"].get("description") or "",
                "input_schema": tool["function"].get("parameters")
                or {"type": "object", "properties": {}},
            }
            for tool in prompt["tools"]
            if tool.get("type", "function") == "function"
        ]
    return request


# --- Claude's answer -> an llm_serve-style result --------------------------------------------


def cost(key: str, usage) -> float:
    """The call's estimated cost in US$, from MODELS' prices (a fallback model, if one answered,
    is costed as the model asked for)."""
    p = MODELS[key]["prices"]
    uncached = usage.input_tokens or 0
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    written = getattr(usage, "cache_creation_input_tokens", 0) or 0
    prompt_in, out = p["input"], p["output"]
    if p.get("long_above") and uncached + read + written > p["long_above"]:
        prompt_in, out = p["long_input"], p["long_output"]
    dollars = (
        uncached * prompt_in
        + read * p["cache_read"]
        + written * p["cache_write"]
        + (usage.output_tokens or 0) * out
    )
    return round(dollars / 1_000_000, 6)


def to_result(message, key: str, want_reasoning: bool) -> dict:
    """What llm_serve would have answered (text, finish_reason, tokens), plus tool_calls ready
    in OpenAI's shape and the call's cost."""
    usage = message.usage
    prompt_tokens = (
        (usage.input_tokens or 0)
        + (getattr(usage, "cache_read_input_tokens", 0) or 0)
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    )
    result = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": usage.output_tokens or 0,
        "cost_usd": cost(key, usage),
        "run_id": RUN_ID,
        "error": None,
    }
    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        return {**result, "text": None, "error": f"Claude declined to answer (refusal: {category})"}
    text, reasoning, calls = [], [], []
    for block in message.content:
        if block.type == "text":
            text.append(block.text)
        elif block.type == "thinking" and getattr(block, "thinking", ""):
            reasoning.append(block.thinking)
        elif block.type == "tool_use":
            calls.append(
                {
                    "id": block.id,
                    "type": "function",
                    "function": {"name": block.name, "arguments": json.dumps(block.input)},
                }
            )
    result["text"] = "".join(text)
    result["reasoning"] = "\n\n".join(reasoning) if want_reasoning and reasoning else None
    result["finish_reason"] = "length" if message.stop_reason == "max_tokens" else "stop"
    if calls:
        result["tool_calls"] = calls
    return result


# --- one person's Claude model ---------------------------------------------------------------


def _client(settings: Settings):
    return anthropic.Anthropic(api_key=api_key(), max_retries=settings.claude_max_retries)


class ClaudeSession:
    """One person's calls to one Claude model. Same methods as Session, no Blythe."""

    def __init__(
        self, user: str, settings: Settings, model: str, client=None, clock=time.monotonic
    ):
        self.user, self.settings, self.model, self.clock = user, settings, model, clock
        self.token = None  # set by Gateway.session, as for Session; not used here
        self.client = client  # made on first use (tests pass a stand-in)
        self.pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, settings.claude_concurrency),
            thread_name_prefix=f"claude-{user}",
        )
        self.lock = threading.Lock()
        self.waiting = 0  # calls not yet sent to the API (all workers busy)
        self.working = 0  # calls the API is answering
        self.shared: dict[str, concurrent.futures.Future] = {}  # prompt key -> waiting call
        self.answers: dict[str, tuple[float, dict]] = {}  # prompt key -> (when, answer)
        self.last_failure: str | None = None

    # Session's interface

    def submit(self, prompt: dict, share: bool = False) -> concurrent.futures.Future:
        key = prompt_key(prompt) if share else None
        with self.lock:
            if key is not None:
                kept = self.answers.get(key)
                if kept and self.clock() - kept[0] <= self.settings.answer_cache_seconds:
                    future: concurrent.futures.Future = concurrent.futures.Future()
                    future.set_result(kept[1])
                    return future
                waiting = self.shared.get(key)
                if waiting is not None and not waiting.done():
                    return waiting
            future = concurrent.futures.Future()
            if key is not None:
                self.shared[key] = future
                future.add_done_callback(lambda f, key=key: self._settled(key, f))
            self.waiting += 1
        self.pool.submit(self._run, prompt, future)
        return future

    def refresh(self, start: bool, timeout: float = 120) -> dict:
        return self.status()

    def running(self) -> bool:
        return api_key() is not None or self.client is not None

    def status(self) -> dict:
        ready = self.running()
        with self.lock:
            return {
                "user": self.user,
                "model": self.model,
                "provider": "claude",
                "run_id": RUN_ID if ready else None,
                "slurm_job_id": None,
                "job_state": "answering" if ready else None,
                "calls_waiting_to_send": self.waiting,
                "calls_with_the_job": self.working,
                "logged_in": False,
                "slurm": {},
                "last_failure": None
                if ready
                else "the gateway has no Claude API key: add ANTHROPIC_API_KEY to the server's"
                " .env and run update.sh (gateway/README.md, Claude models)",
                "last_api_error": self.last_failure,
            }

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    # the work

    def _settled(self, key: str, future: concurrent.futures.Future) -> None:
        with self.lock:
            if self.shared.get(key) is future:
                del self.shared[key]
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

    def _run(self, prompt: dict, future: concurrent.futures.Future) -> None:
        with self.lock:
            self.waiting -= 1
            self.working += 1
        try:
            outcome = self._ask(prompt)
        except BaseException as problem:  # noqa: BLE001 - handed to the caller
            outcome = problem
        finally:
            with self.lock:
                self.working -= 1
        if future.done():  # the caller gave up (cancelled)
            return
        try:
            if isinstance(outcome, BaseException):
                future.set_exception(outcome)
            else:
                future.set_result(outcome)
        except concurrent.futures.InvalidStateError:
            pass

    def _ask(self, prompt: dict) -> dict:
        if not self.running():
            raise GatewayError(self.status()["last_failure"])
        if self.client is None:
            self.client = _client(self.settings)
        want_reasoning = bool((prompt.get("generate") or {}).get("thinking"))
        request = to_request(prompt, self.model, self.settings)
        try:
            message = self._send(request)
        except anthropic.BadRequestError as problem:
            text = str(problem.message)
            lowered = text.lower()
            if "prompt is too long" in lowered or "too many tokens" in lowered:
                return {"error": f"prompt too long ({text})", "run_id": RUN_ID}
            if "credit balance" in lowered:
                raise self._unavailable(f"the Claude API credit has run out ({text})")
            if "output_config" in request and "format" in request["output_config"]:
                # A schema structured outputs can't take: ask for the JSON in words instead.
                log(self.user, f"{self.model}: structured output refused ({text}); asking in words")
                request = to_request(prompt, self.model, self.settings, structured=False)
                try:
                    message = self._send(request)
                except anthropic.BadRequestError as again:
                    raise RequestError(f"Claude API: {again.message}") from again
            else:
                raise RequestError(f"Claude API: {text}") from problem
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as problem:
            raise self._unavailable(
                f"the Claude API refused the gateway's key, ANTHROPIC_API_KEY ({problem.message})"
            ) from problem
        except anthropic.NotFoundError as problem:
            raise self._unavailable(
                f"the Claude API has no model {request['model']} for this key ({problem.message})"
            ) from problem
        except anthropic.RateLimitError as problem:
            raise self._unavailable(f"Claude API rate limit ({problem.message})") from problem
        except anthropic.APIStatusError as problem:
            raise self._unavailable(
                f"Claude API error {problem.status_code} ({problem.message})"
            ) from problem
        except anthropic.APIConnectionError as problem:
            raise self._unavailable(f"couldn't reach the Claude API ({problem})") from problem
        self.last_failure = None
        return to_result(message, self.model, want_reasoning)

    def _send(self, request: dict):
        # Streamed: long answers (and thinking) can take longer than a plain request may.
        with self.client.beta.messages.stream(**request) as stream:
            return stream.get_final_message()

    def _unavailable(self, reason: str) -> GatewayError:
        self.last_failure = reason
        log(self.user, f"{self.model}: {reason}")
        return GatewayError(reason)
