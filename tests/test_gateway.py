"""Tests for the LLM gateway (gateway/): an OpenAI-style API that runs each person's calls on
their own Blythe account, in their own llm_serve job.

Blythe and the job are an in-memory stand-in here (FakeBlythe), Windmill is a stand-in that
knows two tokens, and the job's answers are made up from the prompts. The real job's side has
its own tests in narratrace-slurm.
"""

import gzip
import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from f.dhr.blythe import BlytheError
from gateway.app import Gateway, Windmill, create_app, settings_from_env
from gateway.openai_format import RequestError, parse_tool_calls, to_completion, to_prompt
from gateway.sessions import MODELS, RETIRED, Settings

TOKENS = {"tok-rowan": "rshields2004", "tok-ks": "ks0610"}
MODEL = Settings().default_model  # qwen-27b-bf16-graphs


class Account:
    """One person's Blythe account, with the llm_serve jobs started in it."""

    def __init__(self):
        self.runs, self.logins, self.next_job = {}, [], 5000
        self.resources = {}  # run id -> the gpus and mem_gb start_server asked for
        self.paused = False  # jobs don't answer while paused
        self.fail_every_start = None  # an error every new job fails with
        self.queued = False  # new jobs wait in SLURM's queue (no status.json yet)
        self.cancelled = []  # SLURM jobs cancelled (scancel), in order

    def answer(self, prompt):
        said = prompt["messages"][-1].get("content") or ""
        result = {"id": prompt["id"], "meta": prompt.get("meta"), "error": None}
        if "labels" in prompt:
            return {
                **result,
                "answer": prompt["labels"][0],
                "probabilities": {prompt["labels"][0]: 0.9},
                "prompt_tokens": 5,
            }
        result.update(prompt_tokens=7, completion_tokens=3, reasoning=None, finish_reason="stop")
        if "TOO LONG" in said:
            return {**result, "text": None, "error": "prompt too long (99999 tokens)"}
        if prompt.get("tools"):
            name = prompt["tools"][0]["function"]["name"]
            call = json.dumps({"name": name, "arguments": {"q": said}})
            return {**result, "text": f"Let me look.\n<tool_call>\n{call}\n</tool_call>"}
        if "json_schema" in prompt["generate"]:
            return {**result, "text": json.dumps({"said": said})}
        return {**result, "text": f"echo: {said}"}

    def step(self, run):
        """The job answers (or refuses) everything in its inbox."""
        if self.paused or run["status"]["state"] in ("stopped", "failed"):
            return
        for request_id, prompts in list(run["inbox"].items()):
            del run["inbox"][request_id]
            if any("BAD" in (p["messages"][-1].get("content") or "") for p in prompts):
                run["outbox"][request_id] = (
                    "refused",
                    {"status": "refused", "error": "prompt 'p0': bad"},
                )
                run["events"].append({"request": request_id, "status": "refused"})
                continue
            run["outbox"][request_id] = ("answered", [self.answer(p) for p in prompts])
            run["events"].append({"request": request_id, "status": "answered"})


class FakeBlythe:
    def __init__(self, account):
        self.account, self.open = account, True

    def alive(self):
        return self.open

    def close(self):
        self.open = False

    def start_server(self, run_id, request, hours, gpus=None, mem_gb=None):
        self.account.next_job += 1
        self.account.resources[run_id] = {"gpus": gpus, "mem_gb": mem_gb}
        state = "failed" if self.account.fail_every_start else "waiting"
        if self.account.queued:
            state = None
        self.account.runs[run_id] = {
            "request": request,
            "inbox": {},
            "outbox": {},
            "events": [],
            "status": {"state": state, "error": self.account.fail_every_start},
            "job": str(self.account.next_job),
            "requests": [],
        }
        return {
            "run_dir": f"/home/x/narratrace/runs/{run_id}",
            "slurm_job_id": str(self.account.next_job),
        }

    def add_request(self, run_id, request_id, prompts_gz, callback_url=None):
        run = self.account.runs[run_id]
        if run["status"]["state"] == "stopped":
            raise BlytheError(
                f"The server in {run_id} has stopped or been asked to stop (stopped): start a new one."
            )
        prompts = [json.loads(line) for line in gzip.decompress(prompts_gz).decode().splitlines()]
        run["inbox"][request_id] = prompts
        run["requests"].append((request_id, prompts))

    def events(self, run_id, offset=0):
        run = self.account.runs[run_id]
        if run["status"]["state"] is None:  # still in the queue: no status.json
            return {"events": [], "offset": offset, "status": None}
        self.account.step(run)
        return {
            "events": run["events"][offset:],
            "offset": len(run["events"]),
            "status": dict(run["status"]),
        }

    def collect(self, run_id, request_id):
        state, payload = self.account.runs[run_id]["outbox"][request_id]
        if state == "refused":
            return {"state": "refused", "error": payload}
        lines = "".join(json.dumps(r) + "\n" for r in payload)
        return {
            "state": "answered",
            "summary": {"n_prompts": len(payload)},
            "results": gzip.compress(lines.encode()),
        }

    def cancel(self, job_id):
        run = next(r for r in self.account.runs.values() if r["job"] == job_id)
        run["status"]["state"], run["cancelled"] = "stopped", True
        self.account.cancelled.append(job_id)
        return {"exit_status": 0, "stderr": ""}

    def job_state(self, job_id):
        run = next(r for r in self.account.runs.values() if r["job"] == job_id)
        if run["status"]["state"] is None:
            return {"finished": False, "state": "PENDING", "reason": "Resources"}
        if run["status"]["state"] in ("stopped", "failed"):
            return {"finished": True, "state": "COMPLETED"}
        return {"finished": False, "state": "RUNNING"}


def windmill_stand_in(request: httpx.Request) -> httpx.Response:
    token = request.headers.get("authorization", "")[7:]
    user = TOKENS.get(token)
    if not user:
        return httpx.Response(401, json={"error": "bad token"})
    if request.url.path == "/api/w/dhr/users/whoami":
        return httpx.Response(200, json={"username": user})
    prefix = f"/api/w/dhr/variables/get_value/u/{user}/"
    if request.url.path.startswith(prefix):
        return httpx.Response(200, json=f"value of {request.url.path[len(prefix) :]}")
    return httpx.Response(403, json={"error": "not yours"})


@pytest.fixture
def setup(tmp_path):
    accounts = {user: Account() for user in TOKENS.values()}
    settings = Settings(
        batch_seconds=0.05,
        check_seconds=0.01,
        timeout_seconds=5,
        slurm_check_seconds=0.2,
        max_errors=2,
    )
    windmill = Windmill("http://windmill", "dhr", transport=httpx.MockTransport(windmill_stand_in))

    def connect(user, token):
        accounts[user].logins.append(token)
        return FakeBlythe(accounts[user])

    gateway = Gateway(windmill, settings, tmp_path / "data", connect=connect)
    client = TestClient(create_app(gateway))
    yield client, accounts, gateway
    for session in gateway.sessions.values():
        session.close()


def chat(client, token="tok-ks", **body):
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}], **body}
    return client.post(
        "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {token}"}
    )


def all_prompts(account):
    return [p for run in account.runs.values() for _, prompts in run["requests"] for p in prompts]


def test_a_call_runs_on_the_caller_s_own_account(setup):
    client, accounts, gateway = setup
    reply = chat(client)
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["object"] == "chat.completion" and body["model"] == MODEL
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "echo: hello"}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    assert accounts["ks0610"].logins == ["tok-ks"] and not accounts["rshields2004"].logins
    (run,) = accounts["ks0610"].runs.values()
    assert run["request"]["model"] == MODELS[MODEL]["model"]
    assert run["request"]["idle_minutes"] == 30
    assert all_prompts(accounts["ks0610"])[0]["generate"] == {"max_tokens": 1024}

    headers = {"Authorization": "Bearer tok-ks"}
    status = client.get("/status", headers=headers).json()
    assert status["user"] == "ks0610" and status["run_id"].startswith("gw-")
    assert client.get("/usage", headers=headers).json()["calls"] == 1
    assert client.get("/usage", headers={"Authorization": "Bearer tok-rowan"}).json()["calls"] == 0
    assert client.get("/v1/models", headers=headers).json()["data"][0]["id"] == MODEL
    assert client.get("/health").json()["ok"]


def test_two_people_get_their_own_jobs(setup):
    client, accounts, _ = setup
    assert chat(client, "tok-ks").status_code == 200
    assert chat(client, "tok-rowan").status_code == 200
    assert len(accounts["ks0610"].runs) == 1 and len(accounts["rshields2004"].runs) == 1
    assert accounts["rshields2004"].logins == ["tok-rowan"]


def test_without_a_windmill_token_nothing_happens(setup):
    client, accounts, _ = setup
    assert client.post("/v1/chat/completions", json={}).status_code == 401
    assert chat(client, "not-a-token").status_code == 401
    assert client.get("/status").status_code == 401
    assert all(not a.logins for a in accounts.values())


@pytest.mark.parametrize(
    "body, status",
    [
        ({"model": "gpt-5"}, 404),
        ({"stream": True}, 400),
        ({"n": 2}, 400),
        ({"tool_choice": "required", "tools": []}, 400),
        (
            {
                "messages": [
                    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}
                ]
            },
            400,
        ),
        ({"messages": []}, 400),
    ],
)
def test_what_the_gateway_can_t_do_is_refused(setup, body, status):
    client, accounts, _ = setup
    assert chat(client, **body).status_code == status
    assert not accounts["ks0610"].runs  # refused before anything reached Blythe


def test_tool_calls_come_back_in_openai_s_format(setup):
    client, accounts, _ = setup
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    reply = chat(client, tools=tools).json()
    message = reply["choices"][0]["message"]
    assert reply["choices"][0]["finish_reason"] == "tool_calls"
    assert message["content"] == "Let me look."
    (call,) = message["tool_calls"]
    assert call["type"] == "function" and call["function"]["name"] == "lookup"
    assert json.loads(call["function"]["arguments"]) == {"q": "hello"}
    assert all_prompts(accounts["ks0610"])[0]["tools"] == tools

    chat(client, tools=tools, tool_choice="none")
    assert "tools" not in all_prompts(accounts["ks0610"])[-1]


def test_json_answers_and_label_answers(setup):
    client, accounts, _ = setup
    schema = {"type": "object", "properties": {"said": {"type": "string"}}}
    reply = chat(
        client,
        response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": schema}},
    )
    assert json.loads(reply.json()["choices"][0]["message"]["content"]) == {"said": "hello"}
    assert all_prompts(accounts["ks0610"])[-1]["generate"]["json_schema"] == schema

    reply = chat(client, labels=["A", "B"]).json()
    assert reply["choices"][0]["message"]["content"] == "A"
    assert reply["choices"][0]["message"]["label_probabilities"] == {"A": 0.9}
    assert all_prompts(accounts["ks0610"])[-1]["labels"] == ["A", "B"]


def test_errors_from_the_job_become_openai_errors(setup):
    client, _, _ = setup
    reply = chat(client, messages=[{"role": "user", "content": "TOO LONG"}])
    assert reply.status_code == 400 and reply.json()["error"]["code"] == "context_length_exceeded"
    reply = chat(client, messages=[{"role": "user", "content": "BAD"}])
    assert reply.status_code == 400 and "bad" in reply.json()["error"]["message"]


def test_calls_arriving_together_go_to_the_gpu_together(setup):
    client, accounts, gateway = setup
    gateway.settings.batch_seconds = 0.5  # wide enough for six threads, however busy the machine
    replies = {}

    def call(n):
        replies[n] = chat(client, messages=[{"role": "user", "content": f"question {n}"}]).json()

    threads = [threading.Thread(target=call, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {n: r["choices"][0]["message"]["content"] for n, r in replies.items()} == {
        n: f"echo: question {n}" for n in range(6)
    }
    (run,) = accounts["ks0610"].runs.values()
    assert len(run["requests"]) == 1  # six calls, sent as one request


def test_a_job_that_stopped_is_replaced(setup):
    client, accounts, _ = setup
    assert chat(client).status_code == 200
    (first,) = accounts["ks0610"].runs.values()
    first["status"]["state"] = "stopped"  # it went idle and stopped
    assert chat(client).status_code == 200
    assert len(accounts["ks0610"].runs) == 2


def test_calls_waiting_on_a_job_that_ends_go_to_a_new_one(setup):
    client, accounts, gateway = setup
    account = accounts["ks0610"]
    account.paused = True
    reply = {}
    thread = threading.Thread(target=lambda: reply.update(r=chat(client)))
    thread.start()
    deadline = time.monotonic() + 3
    while not account.runs and time.monotonic() < deadline:
        time.sleep(0.01)
    (first,) = account.runs.values()
    first["status"]["state"] = "stopped"  # e.g. its time limit came
    account.paused = False
    thread.join()
    assert reply["r"].status_code == 200 and len(account.runs) == 2


def test_a_job_that_keeps_failing_fails_the_call_with_its_error(setup):
    client, accounts, _ = setup
    accounts["ks0610"].fail_every_start = "CUDA out of memory"
    reply = chat(client)
    assert reply.status_code == 502 and "CUDA out of memory" in reply.json()["error"]["message"]
    assert len(accounts["ks0610"].runs) == 2  # tried a second job before giving up


def test_a_call_that_waits_too_long_gets_a_timeout(setup):
    client, accounts, gateway = setup
    gateway.settings.timeout_seconds = 0.3
    accounts["ks0610"].paused = True
    reply = chat(client)
    assert reply.status_code == 504 and "GPU" in reply.json()["error"]["message"]


def test_the_openai_client_works_against_it(setup):
    client, _, _ = setup
    openai = pytest.importorskip("openai")
    llm = openai.OpenAI(base_url="http://testserver/v1", api_key="tok-ks", http_client=client)
    reply = llm.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "hi"}])
    assert reply.choices[0].message.content == "echo: hi"
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    reply = llm.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "x"}], tools=tools
    )
    assert reply.choices[0].message.tool_calls[0].function.name == "lookup"
    with pytest.raises(openai.BadRequestError):
        llm.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "TOO LONG"}])
    with pytest.raises(openai.AuthenticationError):
        openai.OpenAI(
            base_url="http://testserver/v1", api_key="nope", http_client=client
        ).models.list()


def test_windmill_reads_only_the_caller_s_own_variables(setup):
    _, _, gateway = setup
    assert gateway.windmill.user("tok-ks") == "ks0610"
    get = gateway.windmill.variables("tok-ks")
    assert get("u/ks0610/blythe_username") == "value of blythe_username"
    with pytest.raises(httpx.HTTPStatusError):
        get("u/rshields2004/blythe_ssh_key")  # Windmill refuses someone else's


# ---------------------------------------------------------------- the OpenAI translation


def test_requests_become_llm_serve_prompts():
    prompt = to_prompt(
        {
            "messages": [
                {"role": "developer", "content": "Be brief."},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "done"},
            ],
            "max_completion_tokens": 50,
            "temperature": 0.2,
            "stop": "END",
            "seed": 3,
            "response_format": {"type": "json_object"},
            "thinking": False,
            "frequency_penalty": 0,
            "user": "ignored",
        },
        "p",
    )
    assert prompt["messages"][0] == {"role": "system", "content": "Be brief."}
    assert prompt["messages"][1]["content"] == "ab"
    assert prompt["messages"][2]["tool_calls"][0]["function"]["name"] == "f"
    assert prompt["messages"][3] == {"role": "tool", "content": "done", "tool_call_id": "c1"}
    assert prompt["generate"] == {
        "max_tokens": 50,
        "temperature": 0.2,
        "seed": 3,
        "stop": ["END"],
        "json_schema": {"type": "object"},
    }
    for bad in (
        {"messages": [{"role": "user", "content": "x"}], "frequency_penalty": 0.5},
        {"messages": [{"role": "user", "content": "x"}], "labels": ["A"], "tools": [{}]},
        {"messages": [{"role": "tool", "content": "x"}], "labels": ["A"]},
        {"messages": [{"role": "user", "content": "x"}], "response_format": {"type": "xml"}},
        {"messages": [{"role": "robot", "content": "x"}]},
    ):
        with pytest.raises(RequestError):
            to_prompt(bad, "p")


def test_qwen_tool_calls_are_read():
    text = 'Two calls.\n<tool_call>\n{"name": "a", "arguments": {"x": 1}}\n</tool_call>\n<tool_call>{"name": "b", "arguments": "{\\"y\\": 2}"}</tool_call>'
    rest, calls = parse_tool_calls(text)
    assert rest == "Two calls."
    assert [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls] == [
        ("a", {"x": 1}),
        ("b", {"y": 2}),
    ]
    assert len({c["id"] for c in calls}) == 2
    assert parse_tool_calls("<tool_call>not json</tool_call>") == (
        "<tool_call>not json</tool_call>",
        [],
    )
    only = parse_tool_calls('<tool_call>{"name": "a", "arguments": {}}</tool_call>')
    assert only[0] is None and only[1][0]["function"]["arguments"] == "{}"


def test_thinking_comes_back_separately():
    result = {
        "text": "Answer.",
        "reasoning": "Because.",
        "finish_reason": "stop",
        "prompt_tokens": 1,
        "completion_tokens": 2,
    }
    message = to_completion(result, MODEL, had_tools=False)["choices"][0]["message"]
    assert message == {"role": "assistant", "content": "Answer.", "reasoning_content": "Because."}


# ---------------------------------------------------------------- the team's helpers


def test_the_helper_and_the_windmill_chat_script(setup, monkeypatch):
    client, accounts, _ = setup
    openai = pytest.importorskip("openai")
    from f.dhr import llm
    from f.dhr.tools import llm_chat

    monkeypatch.delenv("WM_TOKEN", raising=False)
    monkeypatch.delenv("WINDMILL_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="No Windmill token"):
        llm.connection()
    monkeypatch.setenv("WM_TOKEN", "tok-ks")  # as inside a Windmill run
    assert llm.connection() == ("http://llm-gateway:8000/v1", "tok-ks")
    monkeypatch.setenv("NARRATRACE_LLM_URL", "http://127.0.0.1:8100/v1")  # a laptop's tunnel
    assert llm.connection()[0] == "http://127.0.0.1:8100/v1"

    def gateway_client():
        return openai.OpenAI(base_url="http://testserver/v1", api_key="tok-ks", http_client=client)

    monkeypatch.setattr(llm_chat, "client", gateway_client)
    assert llm_chat.main(question="hello")["answer"] == "echo: hello"
    labelled = llm_chat.main(question="A or B?", labels=["A", "B"])
    assert labelled["answer"] == "A" and labelled["label_probabilities"] == {"A": 0.9}
    assert llm_chat.main(question="x", json_schema={"type": "object"})["answer"] == {"said": "x"}
    assert accounts["ks0610"].logins and not accounts["rshields2004"].logins


def test_a_call_that_timed_out_doesn_t_break_the_session(setup):
    client, accounts, gateway = setup
    gateway.settings.timeout_seconds = 0.3
    accounts["ks0610"].paused = True
    assert chat(client).status_code == 504  # cancelled while the job was busy
    gateway.settings.timeout_seconds = 5
    (run,) = accounts["ks0610"].runs.values()
    run["status"]["state"] = "stopped"  # its job then ends, with the cancelled call waiting
    accounts["ks0610"].paused = False
    reply = chat(client)
    assert (
        reply.status_code == 200
        and reply.json()["choices"][0]["message"]["content"] == "echo: hello"
    )
    assert gateway.sessions[("ks0610", MODEL)].thread.is_alive()


def test_the_only_blythe_model_is_full_precision_qwen_with_cuda_graphs(setup):
    """qwen-27b-bf16-graphs (1 Dec 2026: the only Blythe model left): Qwen3.8-27B in BF16 on
    two L40s, CUDA graphs on (no enforce_eager), and 131,072-token prompts. The other models
    are Claude's, through Anthropic's API (19 Dec 2026, test_claude.py)."""
    client, accounts, gateway = setup
    assert chat(client, model="default").status_code == 200
    ((run_id, run),) = accounts["ks0610"].runs.items()
    assert MODEL == "qwen-27b-bf16-graphs"
    assert {k for k, m in MODELS.items() if m.get("provider", "blythe") == "blythe"} == {MODEL}
    assert accounts["ks0610"].resources[run_id] == {"gpus": 2, "mem_gb": 120}
    request = run["request"]
    assert request["model"] == "Qwen/Qwen3.8-27B" and request["max_model_len"] == 131072
    assert request["max_num_seqs"] == 64
    assert request["engine"] == {"tensor_parallel_size": 2, "disable_custom_all_reduce": True}


def test_removed_models_lead_to_the_one_left(setup):
    """Wikis built on a removed model still name it (their WeKnora entry, wiki.instances.model):
    by key, or by Hugging Face name as entries made before 26 Nov do. Every one gets the same
    job: one per person, not one per old name."""
    client, accounts, gateway = setup
    account = accounts["ks0610"]
    for name in ("qwen-27b-bf16", "qwen-27b-fp8", "Qwen/Qwen3.8-27B-FP8", "Qwen/Qwen3.8-27B"):
        reply = chat(client, model=name)
        assert reply.status_code == 200, reply.text
        assert reply.json()["model"] == "qwen-27b-bf16-graphs"
    assert [run["request"]["model"] for run in account.runs.values()] == ["Qwen/Qwen3.8-27B"]
    assert account.logins == ["tok-ks"]

    unknown = chat(client, model="gpt-4o")
    assert unknown.status_code == 404 and "qwen-27b-bf16-graphs" in unknown.text
    listed = client.get("/v1/models", headers={"Authorization": "Bearer tok-ks"}).json()
    assert listed["default"] == "qwen-27b-bf16-graphs"
    assert listed["retired"] == RETIRED
    assert listed["data"][0] == (
        {
            "id": "qwen-27b-bf16-graphs",
            "object": "model",
            "owned_by": "narratrace",
            "label": "Qwen3.8 27B BF16 graphs",
            "model": "Qwen/Qwen3.8-27B",
            "context_window": 131072,
            "concurrency": 64,
            "gpus": 2,
            "provider": "blythe",
        }
    )
    assert [m["id"] for m in listed["data"][1:]] == [
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ]


def test_the_default_model_is_one_setting(monkeypatch):
    monkeypatch.setenv("GATEWAY_DEFAULT_MODEL", "qwen-27b-bf16-graphs")
    settings = settings_from_env()
    assert settings.resolve("default") == settings.resolve(None) == "qwen-27b-bf16-graphs"
    assert settings.resolve("llama") is None
    # An .env written before 1 Dec still naming a removed model doesn't stop the gateway.
    monkeypatch.setenv("GATEWAY_DEFAULT_MODEL", "qwen-27b-bf16")
    assert settings_from_env().default_model == "qwen-27b-bf16-graphs"
    monkeypatch.setenv("GATEWAY_DEFAULT_MODEL", "fp16")
    with pytest.raises(ValueError, match="GATEWAY_DEFAULT_MODEL"):
        settings_from_env()


def test_start_returns_at_once_while_the_job_waits_days_for_gpus(setup):
    """f/dhr/O2/pipeline starts the job, then checks back every few minutes (26 Nov 2026:
    one call held open for the whole SLURM wait timed out after 70 minutes)."""
    client, accounts, gateway = setup
    account, headers = accounts["ks0610"], {"Authorization": "Bearer tok-ks"}
    account.queued = True
    started = client.post("/start?model=qwen-27b-bf16-graphs", headers=headers).json()
    assert started["model"] == "qwen-27b-bf16-graphs"
    assert started["job_state"] == "submitted" and started["slurm"]["state"] == "PENDING"
    assert len(account.runs) == 1
    waiting = client.get("/status?refresh=true&model=default", headers=headers).json()
    assert waiting["slurm"] == {"finished": False, "state": "PENDING", "reason": "Resources"}
    assert client.post("/start", headers=headers).json()["run_id"] == started["run_id"]
    assert len(account.runs) == 1  # starting again doesn't submit a second job

    account.runs[started["run_id"]]["status"]["state"] = "waiting"  # SLURM gave it GPUs
    ready = client.get("/status?refresh=true", headers=headers).json()
    assert ready["job_state"] == "waiting" and ready["slurm"]["state"] == "RUNNING"
    assert chat(client).status_code == 200


def test_start_replaces_a_job_that_has_stopped_and_reports_one_that_failed(setup):
    client, accounts, gateway = setup
    account, headers = accounts["ks0610"], {"Authorization": "Bearer tok-ks"}
    first = client.post("/start", headers=headers).json()["run_id"]
    account.runs[first]["status"]["state"] = "stopped"  # idle for 30 minutes
    second = client.post("/start", headers=headers).json()
    assert second["run_id"] != first and second["job_state"] == "submitted"

    account.runs[second["run_id"]]["status"] = {"state": "failed", "error": "GPUs can't talk"}
    seen = client.get("/status?refresh=true", headers=headers).json()
    assert seen["last_failure"] == "GPUs can't talk" and seen["run_id"] is None
    assert client.get("/status", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/start?model=llama", headers=headers).status_code == 404


# --- the call history of each wiki build (29 Nov 2026) ---------------------------------


def calls(client, token="tok-ks", **params):
    reply = client.get("/calls", params=params, headers={"Authorization": f"Bearer {token}"})
    assert reply.status_code == 200, reply.text
    return reply.json()["data"]


def test_every_call_is_recorded_with_its_build_and_step(setup):
    """WeKnora sends X-NarraTrace-Build from the person's model entry while their build runs."""
    client, _, _ = setup
    build = {"X-NarraTrace-Build": "wiki-20261129-1"}
    page = "<page_metadata>\n  <slug>agency/cps</slug>\n</page_metadata>\nWrite the page."
    folders = "You are organizing a wiki knowledge base into a navigation directory. Assign..."
    for content in (page, folders):
        reply = client.post(
            "/v1/chat/completions",
            json={"model": MODEL, "messages": [{"role": "user", "content": content}]},
            headers={"Authorization": "Bearer tok-ks", **build},
        )
        assert reply.status_code == 200, reply.text
    assert chat(client).status_code == 200  # no build: llm_chat, a question in WeKnora...
    reply = chat(client, messages=[{"role": "user", "content": "TOO LONG"}])  # fails
    assert reply.status_code == 400

    mine = calls(client)
    assert [c["purpose"] for c in mine] == ["page_write", "folders", "other", "other"]
    assert [c["status"] for c in mine] == ["ok", "ok", "ok", "error"]
    assert "prompt too long" in mine[-1]["error"] and mine[-1]["completion_tokens"] == 0
    assert len({c["id"] for c in mine}) == 4
    first = mine[0]
    assert first["build"] == "wiki-20261129-1" and first["model"] == MODEL
    assert first["prompt_tokens"] == 7 and first["completion_tokens"] == 3
    assert first["run_id"].startswith("gw-") and first["seconds"] >= 0

    assert [c["purpose"] for c in calls(client, build="wiki-20261129-1")] == [
        "page_write",
        "folders",
    ]
    assert calls(client, model="default") == mine  # "default" means the default model
    assert calls(client, token="tok-rowan") == []  # only ever your own calls
    later = calls(client, since=first["at"] + 3600)
    assert later == []
    # /usage still counts answered calls only.
    headers = {"Authorization": "Bearer tok-ks"}
    assert client.get("/usage", headers=headers).json()["calls"] == 3


def test_our_own_code_names_its_step_and_a_timeout_is_recorded(setup):
    client, _, gateway = setup
    reply = client.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": [{"role": "user", "content": "translate"}]},
        headers={
            "Authorization": "Bearer tok-ks",
            "X-NarraTrace-Build": "b1",
            "X-NarraTrace-Purpose": "folder_translation",
        },
    )
    assert reply.status_code == 200
    gateway.settings.timeout_seconds = 0.3
    setup[1]["ks0610"].paused = True  # the job doesn't answer: waiting for a GPU
    reply = client.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": [{"role": "user", "content": "hello"}]},
        headers={"Authorization": "Bearer tok-ks", "X-NarraTrace-Build": "b1"},
    )
    assert reply.status_code == 504
    first, second = calls(client, build="b1")
    assert first["purpose"] == "folder_translation" and first["status"] == "ok"
    assert second["status"] == "timeout" and "GPU" in second["error"]
    assert second["purpose"] == "other" and second["prompt_tokens"] == 0


def test_calls_recorded_before_the_history_existed_still_come_back(setup):
    client, _, gateway = setup
    gateway.data.mkdir(parents=True, exist_ok=True)
    old = {
        "at": 1764000000,
        "user": "ks0610",
        "model": MODEL,
        "kind": "chat",
        "run_id": "gw-1",
        "seconds": 4.2,
        "prompt_tokens": 900,
        "completion_tokens": 120,
    }
    (gateway.data / "usage.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
    (got,) = calls(client)
    assert got["status"] == "ok" and got["purpose"] == "unknown" and got["build"] is None
    assert got["id"].startswith("u") and got["prompt_tokens"] == 900
    assert calls(client)[0]["id"] == got["id"]  # the same id every time


def test_each_weknora_step_is_recognised_from_its_prompt():
    from gateway.purposes import DESCRIPTIONS, STEPS, purpose

    def body(system, user="..."):
        return {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]
        }

    for name, _, phrase in STEPS:
        assert purpose(body(f"Intro. {phrase} more text")) == name, name
        assert name in DESCRIPTIONS
    # WeKnora's candidate prompt also says "entities AND key concepts": candidates, not extraction.
    candidate = (
        "You are a knowledge extraction system. Analyze the following document and list all"
        " significant entities AND key concepts as a lightweight candidate set."
    )
    assert purpose(body(candidate)) == "candidates"
    assert purpose(body("hello")) == "other"
    assert purpose(body("hello"), given="folder_translation") == "folder_translation"
    parts = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": "<page_metadata>"}]}]
    }
    assert purpose(parts) == "page_write"


# ---------------------------------------------------------------- gateway keys (WeKnora)


def fake_load_account(user, get_variable):
    """Reads the variables the real one reads, without checking an SSH key or 2FA secret."""
    found = {}
    for name in (
        "blythe_username",
        "blythe_ssh_key",
        "blythe_key_passphrase",
        "blythe_totp_secret",
    ):
        try:
            found[name] = get_variable(f"u/{user}/{name}")
        except Exception:  # noqa: BLE001 - as load_account: a missing variable
            found[name] = None
    if not found["blythe_ssh_key"]:
        raise BlytheError(f"{user} has no Blythe account set up in Windmill")
    return found


def test_weknora_gets_a_gateway_key_and_its_calls_run_on_the_owners_account(setup, monkeypatch):
    """1 Dec 2026: WeKnora entries use a gateway key, not a Windmill token. A key is handed
    out only to the owner's own Windmill token, and calls made with it run as the owner."""
    import gateway.app as app_module

    monkeypatch.setattr(app_module, "load_account", fake_load_account)
    client, accounts, gateway = setup
    reply = client.post("/keys", headers={"Authorization": "Bearer tok-ks"})
    assert reply.status_code == 200, reply.text
    key = reply.json()["key"]
    assert reply.json()["user"] == "ks0610" and key.startswith("ntk_ks0610_")
    assert client.post("/keys", headers={"Authorization": "Bearer tok-ks"}).json()["key"] == key

    answered = chat(client, token=key)
    assert answered.status_code == 200, answered.text
    assert accounts["ks0610"].logins == [key] and accounts["rshields2004"].logins == []

    # The copy of the Blythe set-up behind the key: encrypted, and only the owner's.
    stored = gateway.keys.variables("ks0610")
    assert stored["u/ks0610/blythe_ssh_key"] == "value of blythe_ssh_key"
    raw = (gateway.data / "keys" / "accounts" / "ks0610.enc").read_bytes()
    assert b"blythe_ssh_key" not in raw
    read = gateway.variable_reader("ks0610", key)
    assert read("u/ks0610/blythe_totp_secret") == "value of blythe_totp_secret"
    with pytest.raises(KeyError):
        read("u/rshields2004/blythe_ssh_key")
    with pytest.raises(BlytheError, match="no copy"):
        gateway.variable_reader("rshields2004", gateway.keys.key("rshields2004"))


def test_a_gateway_key_cant_be_forged_or_used_to_get_another(setup, monkeypatch):
    import gateway.app as app_module

    monkeypatch.setattr(app_module, "load_account", fake_load_account)
    client, accounts, gateway = setup
    key = client.post("/keys", headers={"Authorization": "Bearer tok-ks"}).json()["key"]
    forged = key.replace("ntk_ks0610_", "ntk_rshields2004_")
    assert chat(client, token=forged).status_code == 401
    assert chat(client, token=key[:-1] + ("0" if key[-1] != "0" else "1")).status_code == 401
    assert client.post("/keys", headers={"Authorization": f"Bearer {key}"}).status_code == 403
    assert accounts["rshields2004"].logins == []

    # A new secret (the file deleted, the gateway restarted) cancels every key.
    (gateway.data / "keys" / "secret").unlink()
    assert chat(client, token=key).status_code == 401


def test_no_key_without_a_complete_blythe_set_up(setup, monkeypatch):
    import gateway.app as app_module

    def incomplete(user, get_variable):
        raise BlytheError(f"{user} has no Blythe account set up in Windmill")

    monkeypatch.setattr(app_module, "load_account", incomplete)
    client, _, gateway = setup
    reply = client.post("/keys", headers={"Authorization": "Bearer tok-ks"})
    assert reply.status_code == 400 and "Blythe" in reply.json()["error"]["message"]
    assert gateway.keys.variables("ks0610") is None


# --- 4 Dec 2026: work waiting for the model is never given up -------------------------------
# WeKnora (calling with a gateway key) hears "model unavailable" instead of waiting an hour,
# sends the call again later without using a retry (server/weknora-app/narratrace.patch), and
# a call sent again gets the first one's answer instead of a second place in the job's queue.


@pytest.fixture
def weknora(setup, monkeypatch):
    import gateway.app as app_module

    monkeypatch.setattr(app_module, "load_account", fake_load_account)
    client, accounts, gateway = setup
    gateway.settings.unavailable_seconds = 0.3
    gateway.settings.patient_seconds = 5
    key = client.post("/keys", headers={"Authorization": "Bearer tok-ks"}).json()["key"]
    return client, accounts["ks0610"], gateway, key


def test_weknora_hears_model_unavailable_while_the_job_waits_for_a_gpu(weknora):
    from gateway.app import MODEL_UNAVAILABLE

    client, account, gateway, key = weknora
    account.queued = True  # SLURM keeps the job queued: no GPU yet
    reply = chat(client, token=key)
    assert reply.status_code == 503, reply.text
    body = reply.json()["error"]
    assert body["code"] == MODEL_UNAVAILABLE and MODEL_UNAVAILABLE in body["message"]
    assert reply.headers["Retry-After"] == "60"
    (record,) = calls(client)
    assert record["status"] == "unavailable" and "GPU" in record["error"]
    assert len(record["prompt"]) == 24

    # A Windmill token's call (our own scripts) still waits, as before.
    gateway.settings.timeout_seconds = 0.6
    started = time.monotonic()
    assert chat(client, messages=[{"role": "user", "content": "other"}]).status_code == 504
    assert time.monotonic() - started >= 0.5


def test_a_call_sent_again_waits_for_the_first_and_the_gpu_does_it_once(weknora):
    client, account, gateway, key = weknora
    account.paused = True  # the job is up but busy
    gateway.settings.patient_seconds = 0.4
    assert chat(client, token=key).status_code == 503  # gave up waiting: "send it again"
    assert len(all_prompts(account)) == 1
    replies = []
    threads = [
        threading.Thread(target=lambda: replies.append(chat(client, token=key))) for _ in range(2)
    ]
    gateway.settings.patient_seconds = 5
    for thread in threads:
        thread.start()
    time.sleep(0.3)
    account.paused = False
    for thread in threads:
        thread.join()
    assert [r.status_code for r in replies] == [200, 200]
    assert len(all_prompts(account)) == 1  # three sends, one prompt for the GPU
    # Answered now, so sending it again is answered at once, still without the GPU.
    again = chat(client, token=key)
    assert again.status_code == 200
    assert again.json()["choices"][0]["message"]["content"] == "echo: hello"
    assert len(all_prompts(account)) == 1
    records = calls(client)
    assert [r["status"] for r in records] == ["unavailable", "ok", "ok", "ok"]
    assert len({r["prompt"] for r in records}) == 1


def test_a_failing_job_is_model_unavailable_for_weknora_but_not_a_bad_prompt(weknora):
    from gateway.app import MODEL_UNAVAILABLE

    client, account, gateway, key = weknora
    account.fail_every_start = "CUDA out of memory"
    reply = chat(client, token=key)
    assert reply.status_code == 503 and reply.json()["error"]["code"] == MODEL_UNAVAILABLE
    assert "CUDA out of memory" in reply.json()["error"]["message"]
    account.fail_every_start = None
    reply = chat(client, token=key, messages=[{"role": "user", "content": "TOO LONG"}])
    assert reply.status_code == 400  # the call itself is wrong: no retrying helps
    reply = chat(client, token=key, messages=[{"role": "user", "content": "BAD"}])
    assert reply.status_code == 400


def test_other_callers_calls_are_never_shared(setup):
    client, accounts, _ = setup
    assert chat(client).status_code == 200
    assert chat(client).status_code == 200
    assert len(all_prompts(accounts["ks0610"])) == 2


# --- the job remembered across restarts (12 Dec 2026) ----------------------------------


def restarted(gateway, accounts):
    """A new gateway on the same /data, as after the container is restarted."""
    from gateway.app import Gateway

    def connect(user, token):
        accounts[user].logins.append(token)
        return FakeBlythe(accounts[user])

    fresh = Gateway(gateway.windmill, gateway.settings, gateway.data, connect=connect)
    return TestClient(create_app(fresh)), fresh


def test_a_restarted_gateway_picks_up_its_job_instead_of_submitting_another(setup):
    """9-11 Dec 2026: 20 restarts left 20 jobs in SLURM, each forgotten by the gateway."""
    client, accounts, gateway = setup
    account, headers = accounts["ks0610"], {"Authorization": "Bearer tok-ks"}
    account.queued = True
    first = client.post("/start", headers=headers).json()
    assert first["job_state"] == "submitted"

    client2, gateway2 = restarted(gateway, accounts)
    try:
        status = client2.get("/status", headers=headers).json()
        assert status["run_id"] == first["run_id"]
        assert status["slurm_job_id"] == first["slurm_job_id"]
        assert client2.post("/start", headers=headers).json()["run_id"] == first["run_id"]
        account.runs[first["run_id"]]["status"]["state"] = "waiting"  # SLURM gave it GPUs
        assert chat(client2).status_code == 200
        assert len(account.runs) == 1 and account.cancelled == []
    finally:
        for session in gateway2.sessions.values():
            session.close()


def test_a_new_job_first_cancels_the_earlier_ones_slurm_still_lists(setup):
    client, accounts, gateway = setup
    account, headers = accounts["ks0610"], {"Authorization": "Bearer tok-ks"}
    account.queued = True
    older = client.post("/start", headers=headers).json()
    session = gateway.sessions[("ks0610", MODEL)]
    # A job submitted before a restart that lost track of it (the state file of the gateway
    # before this change knew nothing): it is still queued in SLURM.
    session.earlier_jobs.append(older["slurm_job_id"])
    session.run_id = session.slurm_job_id = session.state = None
    session._save()

    client2, gateway2 = restarted(gateway, accounts)
    try:
        account.queued = False
        assert chat(client2).status_code == 200
        assert account.cancelled == [older["slurm_job_id"]]  # cancelled, never answered
        assert len(account.runs) == 2
        # A finished job is just dropped from the list, without a scancel.
        session2 = gateway2.sessions[("ks0610", MODEL)]
        (current,) = [r for r in account.runs.values() if not r.get("cancelled")]
        current["status"]["state"] = "stopped"  # went idle
        assert chat(client2).status_code == 200
        assert account.cancelled == [older["slurm_job_id"]]
        assert session2.earlier_jobs == []
    finally:
        for s in gateway2.sessions.values():
            s.close()


def test_the_call_history_is_read_a_line_at_a_time(setup):
    """check_wiki reads /usage and /calls every 5 minutes; by 9 Dec usage.jsonl had 260,000+
    lines and reading it whole ran the gateway out of memory."""
    client, _, gateway = setup
    headers = {"Authorization": "Bearer tok-ks"}
    gateway.data.mkdir(parents=True, exist_ok=True)
    lines = []
    for n in range(3000):
        lines.append(
            {
                "user": "ks0610" if n % 3 else "rshields2004",
                "id": f"c{n}",
                "at": n,
                "build": "wiki-1" if n % 2 else "wiki-2",
                "status": "ok" if n % 5 else "unavailable",
                "prompt_tokens": 10,
                "completion_tokens": 1,
            }
        )
    (gateway.data / "usage.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in lines), encoding="utf-8"
    )
    mine = [e for e in lines if e["user"] == "ks0610"]
    answered = [e for e in mine if e["status"] == "ok"]
    usage = client.get("/usage", headers=headers).json()
    assert usage["calls"] == len(answered) and usage["prompt_tokens"] == 10 * len(answered)

    gateway.record({"user": "ks0610", "id": "new", "at": 5000, "status": "ok", "prompt_tokens": 4})
    with open(gateway.data / "usage.jsonl", "a", encoding="utf-8") as f:
        f.write('{"user": "ks0610", "id": "half-writ')  # a line still being written
    usage = client.get("/usage", headers=headers).json()
    assert usage["calls"] == len(answered) + 1
    assert usage["prompt_tokens"] == 10 * len(answered) + 4

    newest = calls(client, build="wiki-1", limit=5)
    expected = [e["id"] for e in mine if e["build"] == "wiki-1"][-5:]
    assert [c["id"] for c in newest] == expected
    assert len(calls(client, limit=0)) == len(mine) + 1


def test_a_waiting_call_keeps_its_prompt_compressed():
    import concurrent.futures

    from gateway.sessions import Call

    prompt = {"messages": [{"role": "user", "content": "the same review text " * 5000}]}
    call = Call(prompt, concurrent.futures.Future())
    assert call.prompt == prompt
    assert len(call._data) < len(json.dumps(prompt)) / 20
