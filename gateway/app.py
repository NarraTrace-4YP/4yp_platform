"""The LLM gateway: an OpenAI-style API to the model on Blythe, for the team's code.

Run with `uvicorn --factory gateway.app:create_app` (gateway/Dockerfile does).

    POST /v1/chat/completions   OpenAI's chat completions (see openai_format.py for what
                                is supported, and the extra "labels" and "thinking")
    GET  /v1/models             the model it serves
    GET  /status                your session: your job on Blythe and your waiting calls
    GET  /usage                 your calls, tokens and (Claude models) estimated cost so far
    GET  /calls                 your calls one by one (?build=... for one wiki build)
    POST /keys                  your gateway key, for WeKnora (with your Windmill token)
    GET  /health                for Docker's health check (no key needed)

The API key is your Windmill token: WM_TOKEN inside a Windmill script, or a token you make
in Windmill (Account settings > Tokens) for your own laptop. The gateway asks Windmill who
the token belongs to, reads that person's own Blythe variables with the same token
(u/<them>/blythe_*, as f/dhr/blythe.py does), and runs their calls on their own Blythe
account, in their own llm_serve job. It only ever acts as the person whose token it holds.

WeKnora uses a gateway key instead (ntk_..., keys.py): POST /keys hands a person theirs, when
called with their own Windmill token, and keeps a copy of their Blythe variables for calls
made with the key. The O2 pipeline does this at every build, so nobody sets WeKnora up.

It is only reachable inside the project server: from Windmill scripts as
http://llm-gateway:8000/v1, and from a laptop through an SSH tunnel to 127.0.0.1:8100
(gateway/README.md).
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import dataclasses
import hashlib
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from f.dhr.blythe import Blythe, BlytheError, load_account

from .claude import ClaudeSession
from .keys import PREFIX as KEY_PREFIX
from .keys import Keys
from .openai_format import RequestError, to_completion, to_prompt
from .purposes import purpose as call_purpose
from .sessions import (
    MODELS,
    RETIRED,
    GatewayError,
    Session,
    Settings,
    describe,
    is_api,
    prompt_key,
)

# In the body of a 503 telling WeKnora the model is unavailable (4 Dec 2026). Our WeKnora build
# looks for it (server/weknora-app/narratrace.patch, IsModelUnavailable) and then tries the
# call again later without using up a retry, so no work is dropped while a GPU is awaited.
MODEL_UNAVAILABLE = "narratrace_model_unavailable"


def error(status: int, message: str, kind: str, code: str | None = None) -> JSONResponse:
    """An error in OpenAI's shape, so the openai client raises the matching exception."""
    return JSONResponse(
        {"error": {"message": message, "type": kind, "code": code, "param": None}}, status
    )


def model_unavailable(reason: str, retry_after: int = 60) -> JSONResponse:
    """A 503 saying the call couldn't be answered because the model wasn't available (no GPU
    yet, the job ended, Blythe unreachable): try again later; nothing about the call was
    wrong."""
    reply = error(
        503,
        f"The model is unavailable ({MODEL_UNAVAILABLE}): {reason}. Send the call again later.",
        "server",
        MODEL_UNAVAILABLE,
    )
    reply.headers["Retry-After"] = str(retry_after)
    return reply


class Windmill:
    """Asks Windmill who a token belongs to, and reads their variables with it."""

    def __init__(self, url: str, workspace: str, transport=None):
        self.workspace = workspace
        self.http = httpx.Client(base_url=url, timeout=20, transport=transport)
        self.known: dict[str, tuple[str, float]] = {}  # token's hash -> (user, when checked)

    def user(self, token: str) -> str | None:
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = self.known.get(key)
        if cached and time.monotonic() - cached[1] < 60:
            return cached[0]
        response = self.http.get(
            f"/api/w/{self.workspace}/users/whoami", headers={"Authorization": f"Bearer {token}"}
        )
        if response.status_code in (401, 403):
            return None
        response.raise_for_status()
        user = response.json().get("username")
        if user:
            self.known[key] = (user, time.monotonic())
        return user

    def variables(self, token: str):
        def get_variable(path: str):
            response = self.http.get(
                f"/api/w/{self.workspace}/variables/get_value/{path}",
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            return response.json()

        return get_variable


class Gateway:
    def __init__(
        self, windmill: Windmill, settings: Settings, data: Path, connect=None, claude=None
    ):
        self.windmill, self.settings, self.data = windmill, settings, data
        self.claude = claude  # the Anthropic client for Claude models; replaced in the tests
        self.keys = Keys(data / "keys")
        self.sessions: dict[tuple[str, str], Session] = {}  # (user, model key) -> session
        self.lock = threading.Lock()
        # One login at a time per person: their sessions (one per model) share a 2FA secret,
        # and Blythe refuses a code used moments before.
        self.login_locks: dict[str, threading.Lock] = {}
        # connect(user, token) -> a connected Blythe login; replaced in the tests
        self.connect = connect or self._connect
        # Running totals of usage.jsonl per person, and how far into the file they count
        # (12 Dec 2026: see usage()).
        self.totals: dict[str, dict] = {}
        self.totals_read = 0
        self.totals_lock = threading.Lock()  # not self.lock: calls must not wait on a read

    def _connect(self, user: str, token: str):
        account = load_account(user, self.variable_reader(user, token))
        return Blythe(account, keepalive=30).connect()

    def variable_reader(self, user: str, token: str):
        """How to read the person's Blythe variables: from Windmill with their own token, or,
        for a call made with their gateway key (from WeKnora), from the copy POST /keys keeps."""
        if not token.startswith(KEY_PREFIX):
            return self.windmill.variables(token)
        stored = self.keys.variables(user)
        if stored is None:
            raise BlytheError(
                f"The gateway has no copy of {user}'s Blythe set-up yet: run a wiki build"
                " (f/dhr/O2/pipeline), whose first step stores it."
            )

        def get_variable(path: str):
            if path not in stored:
                raise KeyError(path)
            return stored[path]

        return get_variable

    def issue_key(self, user: str, token: str) -> str:
        """The person's gateway key, after storing a copy of their Blythe variables (read with
        their own Windmill token). Raises BlytheError if their Blythe set-up is incomplete."""
        read, found = self.windmill.variables(token), {}

        def get_variable(path: str):
            value = read(path)
            found[path] = value
            return value

        load_account(user, get_variable)  # checks the set-up is complete, reading what it needs
        self.keys.save_variables(user, {p: v for p, v in found.items() if v})
        return self.keys.key(user)

    def _login(self, user: str, session: Session):
        with self.lock:
            lock = self.login_locks.setdefault(user, threading.Lock())
        with lock:
            return self.connect(user, session.token)

    def session(self, user: str, token: str, model: str | None = None) -> Session:
        """The person's session for one model (a key in MODELS; the default if None)."""
        model = model or self.settings.default_model
        with self.lock:
            session = self.sessions.get((user, model))
            if session is None and is_api(model):  # Claude: no Blythe (gateway/claude.py)
                session = ClaudeSession(user, self.settings, model, client=self.claude)
                self.sessions[(user, model)] = session
            elif session is None:
                name = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{user}__{model}")
                session = Session(
                    user,
                    lambda: self._login(user, session),
                    self.settings,
                    model=model,
                    state_file=self.data / "sessions" / f"{name}.json",
                )
                self.sessions[(user, model)] = session
            session.token = token  # the newest, for logging in again later
            return session

    def record(self, entry: dict) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        with self.lock, open(self.data / "usage.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    # Reading the call history (12 Dec 2026). Problem: calls() and usage() read the whole of
    # usage.jsonl into memory at every request, and check_wiki asks for both every 5 minutes.
    # By 9 Dec the DHRC-100 build had written 260,000+ lines (every "model unavailable"
    # answer to WeKnora's resent calls is one), so each read needed more than the gateway's
    # 512 MB: it was killed and restarted 20 times, and each restart forgot its Blythe job
    # (sessions.py). Solution: the file is read a line at a time, calls() keeps only the
    # newest `limit` matches, and usage() keeps running totals, reading only what was added
    # since it last looked.

    def _lines(self, start: int = 0):
        """(line, offset after it) for each whole line of usage.jsonl from byte `start`."""
        path = self.data / "usage.jsonl"
        if not path.exists():
            return
        with open(path, "rb") as f:
            f.seek(start)
            while True:
                raw = f.readline()
                if not raw.endswith(b"\n"):
                    return  # the end, or a line still being written
                start += len(raw)
                line = raw.decode("utf-8").strip()
                if line:
                    yield line, start

    def calls(
        self,
        user: str,
        build: str | None = None,
        model: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """The person's own calls, oldest first, from usage.jsonl (the newest `limit` that
        match; all of them if limit is 0). A call recorded before 29 Nov 2026 has no id,
        build, purpose or status: it gets an id made from its line, status "ok" (only answered
        calls were recorded then) and purpose "unknown"."""
        found: collections.deque = collections.deque(maxlen=limit or None)
        for line, _ in self._lines():
            entry = json.loads(line)
            if entry.get("user") != user:
                continue
            if build is not None and entry.get("build") != build:
                continue
            if model is not None and entry.get("model") != model:
                continue
            at = entry.get("at", 0)
            if (since is not None and at < since) or (until is not None and at > until):
                continue
            found.append(
                {
                    "id": entry.get("id") or "u" + hashlib.sha256(line.encode()).hexdigest()[:20],
                    "status": "ok",
                    "purpose": "unknown",
                    "build": None,
                    "error": None,
                    **entry,
                }
            )
        return list(found)

    def usage(self, user: str) -> dict:
        with self.totals_lock:
            path = self.data / "usage.jsonl"
            if not path.exists() or path.stat().st_size < self.totals_read:
                self.totals, self.totals_read = {}, 0  # the file was removed or replaced
            for line, end in self._lines(self.totals_read):
                entry = json.loads(line)
                if entry.get("status", "ok") == "ok":
                    totals = self.totals.setdefault(
                        entry.get("user"),
                        {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0},
                    )
                    totals["calls"] += 1
                    totals["prompt_tokens"] += entry.get("prompt_tokens", 0)
                    totals["completion_tokens"] += entry.get("completion_tokens", 0)
                    if entry.get("cost_usd"):  # Claude calls (19 Dec 2026): US$, estimated
                        totals["cost_usd"] = round(totals.get("cost_usd", 0) + entry["cost_usd"], 6)
                self.totals_read = end
            totals = dict(self.totals.get(user) or {})
        totals = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0, **totals}
        return {"user": user, **totals}


def settings_from_env() -> Settings:
    given = {}
    for field in dataclasses.fields(Settings):
        value = os.environ.get(f"GATEWAY_{field.name.upper()}")
        if value is not None:  # e.g. GATEWAY_IDLE_MINUTES=45, GATEWAY_DEFAULT_MODEL=<a key>
            given[field.name] = type(field.default)(value)
    return Settings(**given)


def create_app(gateway: Gateway | None = None) -> FastAPI:
    app = FastAPI(title="NarraTrace LLM gateway", docs_url=None, redoc_url=None)
    if gateway is None:
        gateway = Gateway(
            Windmill(
                os.environ.get("WINDMILL_URL", "http://windmill-server:8000"),
                os.environ.get("WINDMILL_WORKSPACE", "dhr"),
            ),
            settings_from_env(),
            Path(os.environ.get("GATEWAY_DATA", "/data")),
        )
    app.state.gateway = gateway

    def caller(request: Request):
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            return None, None, error(401, "Send your Windmill token as the API key.", "auth")
        if token.startswith(KEY_PREFIX):
            user = gateway.keys.user_of(token)
            if not user:
                return (
                    None,
                    None,
                    error(
                        401,
                        "That gateway key isn't valid (or the gateway's secret was renewed): run a"
                        " wiki build, which gives your WeKnora entry a new one.",
                        "auth",
                    ),
                )
            return user, token, None
        try:
            user = gateway.windmill.user(token)
        except httpx.HTTPError as problem:
            return None, None, error(502, f"Couldn't ask Windmill: {problem}", "server")
        if not user:
            return None, None, error(401, "Windmill didn't accept that token.", "auth")
        return user, token, None

    def unknown_model(name):
        return error(
            404,
            f'Model {name!r} isn\'t served here; use one of {sorted(MODELS)} (or "default",'
            f" {gateway.settings.default_model}).",
            "invalid_request_error",
            "model_not_found",
        )

    @app.get("/health")
    def health():
        default = gateway.settings.default_model
        return {"ok": True, "default": default, "model": MODELS[default]["model"]}

    @app.get("/v1/models")
    def models(request: Request):
        user, _, problem = caller(request)
        if problem:
            return problem
        return {
            "object": "list",
            "default": gateway.settings.default_model,
            "data": [describe(key) for key in MODELS],
            # Names of models no longer run (1 Dec 2026) -> the key a call naming them gets,
            # so f/dhr/llm.py can resolve an old build's model the way the gateway does.
            "retired": dict(RETIRED),
        }

    @app.get("/status")
    async def status(request: Request, model: str = "default", refresh: bool = False):
        """Your job for one model as the gateway last saw it; refresh=true asks Blythe first."""
        user, token, problem = caller(request)
        if problem:
            return problem
        key = gateway.settings.resolve(model)
        if key is None:
            return unknown_model(model)
        if refresh:
            return await refreshed(user, token, key, start=False)
        # The session as kept in memory, or as remembered on disk after a restart.
        return gateway.session(user, token, key).status()

    @app.post("/keys")
    def keys(request: Request):
        """Your gateway key, for your WeKnora model entry. Needs your own Windmill token (not a
        gateway key): the gateway reads your Blythe variables with it and keeps a copy."""
        user, token, problem = caller(request)
        if problem:
            return problem
        if token.startswith(KEY_PREFIX):
            return error(403, "Ask for a key with your Windmill token, not a key.", "auth")
        try:
            key = gateway.issue_key(user, token)
        except BlytheError as problem:
            return error(400, str(problem), "invalid_request_error")
        except httpx.HTTPError as problem:
            return error(
                502, f"Couldn't read your Blythe set-up from Windmill: {problem}", "server"
            )
        return {"user": user, "key": key}

    @app.post("/start")
    async def start(request: Request, model: str = "default"):
        """Submits your job for one model if it isn't there, and returns at once (it may then
        wait in SLURM's queue for hours or days: poll /status?refresh=true&model=...)."""
        user, token, problem = caller(request)
        if problem:
            return problem
        key = gateway.settings.resolve(model)
        if key is None:
            return unknown_model(model)
        return await refreshed(user, token, key, start=True)

    async def refreshed(user: str, token: str, key: str, start: bool):
        session = gateway.session(user, token, key)
        try:
            return await asyncio.to_thread(session.refresh, start)
        except (GatewayError, concurrent.futures.TimeoutError) as problem:
            return JSONResponse({"error": {"message": f"{problem}"}}, status_code=502)

    @app.get("/usage")
    def usage(request: Request):
        user, _, problem = caller(request)
        if problem:
            return problem
        return gateway.usage(user)

    @app.get("/calls")
    def calls(
        request: Request,
        build: str | None = None,
        model: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 5000,
    ):
        """Your own calls, oldest first: at (Unix time), id, model, build (the wiki build that
        made it: the X-NarraTrace-Build header), purpose (gateway/purposes.py), status (ok,
        error, timeout, or unavailable: WeKnora was told to send it again later), error,
        seconds, prompt_tokens, completion_tokens, run_id (the job on Blythe), prompt (a
        fingerprint: the same call sent again has the same one; 4 Dec 2026 on). Filter by
        build, model or time (since/until, Unix seconds); limit = newest N."""
        user, _, problem = caller(request)
        if problem:
            return problem
        if model is not None:
            model = gateway.settings.resolve(model) or model
        limit = max(0, min(limit, 50000))
        return {"user": user, "data": gateway.calls(user, build, model, since, until, limit)}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        user, token, problem = caller(request)
        if problem:
            return problem
        try:
            body = await request.json()
        except ValueError:
            return error(400, "The body must be JSON.", "invalid_request_error")
        key = gateway.settings.resolve(body.get("model"))
        if key is None:
            return unknown_model(body.get("model"))
        try:
            prompt = to_prompt(body, "p")
        except RequestError as problem:
            return error(400, str(problem), "invalid_request_error", problem.code)

        # Every call is recorded, answered or not (29 Nov 2026: the call history of each
        # wiki build). The build comes from the X-NarraTrace-Build header, which WeKnora
        # sends from the person's model entry while their build runs (f/dhr/weknora.py).
        started = time.monotonic()
        call = {
            "id": secrets.token_hex(10),
            "at": int(time.time()),
            "user": user,
            "model": key,
            "kind": "labels" if "labels" in prompt else "chat",
            "build": (request.headers.get("x-narratrace-build") or "").strip()[:80] or None,
            "purpose": call_purpose(body, request.headers.get("x-narratrace-purpose")),
        }

        def finish(status: str, problem: str | None = None, **more):
            gateway.record(
                {
                    **call,
                    "status": status,
                    "error": problem[:300] if problem else None,
                    "seconds": round(time.monotonic() - started, 2),
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "run_id": None,
                    **more,
                }
            )

        # WeKnora calls with a gateway key. Its calls are shared (sent again, they get the
        # first one's answer) and, rather than waiting up to an hour, it hears "model
        # unavailable" when no job is running, so it can try again later without giving the
        # work up (4 Dec 2026; sessions.py and server/weknora-app/narratrace.patch).
        weknora = token.startswith(KEY_PREFIX)
        settings = gateway.settings
        session = gateway.session(user, token, key)
        call["prompt"] = prompt_key(prompt)
        future = session.submit(prompt, share=weknora)
        waiting = asyncio.wrap_future(future)
        limit = settings.patient_seconds if weknora else settings.timeout_seconds
        step = max(0.01, min(1.0, settings.unavailable_seconds / 4, limit / 4))
        not_running_since: float | None = None
        unavailable: str | None = None
        while True:
            # asyncio.wait never cancels what it waits for: a shared call carries on.
            done, _ = await asyncio.wait({waiting}, timeout=step)
            if done:
                break
            now = time.monotonic()
            if now - started >= limit:
                unavailable = "no answer in time (waiting for a GPU?)"
                break
            if weknora:
                if session.running():
                    not_running_since = None
                elif not_running_since is None:
                    not_running_since = now
                elif now - not_running_since >= settings.unavailable_seconds:
                    unavailable = "no model job running yet (waiting for a GPU)"
                    break
        if unavailable is not None:
            if weknora:
                finish("unavailable", unavailable)
                return model_unavailable(unavailable)
            future.cancel()
            finish("timeout", unavailable)
            return error(
                504, "No answer in time: the model may still be waiting for a GPU.", "timeout"
            )
        try:
            result = waiting.result()
        except RequestError as problem:
            finish("error", str(problem))
            return error(400, str(problem), "invalid_request_error")
        except (GatewayError, BlytheError) as problem:
            if weknora:  # Blythe or the job failed, not the call: try it again later
                finish("unavailable", str(problem))
                return model_unavailable(str(problem)[:300])
            finish("error", str(problem))
            return error(502, str(problem), "server")
        paid = {"cost_usd": result["cost_usd"]} if result.get("cost_usd") else {}
        if result.get("error"):
            finish("error", result["error"], run_id=result.get("run_id"), **paid)
            if result["error"].startswith("prompt too long"):
                return error(
                    400, result["error"], "invalid_request_error", "context_length_exceeded"
                )
            return error(502, result["error"], "server")
        completion = to_completion(result, key, bool(prompt.get("tools")))
        finish(
            "ok",
            run_id=result.get("run_id"),
            prompt_tokens=completion["usage"]["prompt_tokens"],
            completion_tokens=completion["usage"]["completion_tokens"],
            **paid,
        )
        return completion

    return app
