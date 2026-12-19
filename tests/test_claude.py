"""Tests for the Claude models (gateway/claude.py): the gateway sends their calls to
Anthropic's API instead of a Blythe job. The API is a stand-in here that records each request
and answers from it, so nothing is paid for and no key is needed."""

import json
import threading
from types import SimpleNamespace

import anthropic
import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from gateway.app import Gateway, Windmill, create_app
from gateway.claude import BETAS, to_request
from gateway.openai_format import RequestError
from gateway.sessions import MODELS, Settings, describe
from tests.test_gateway import windmill_stand_in

CLAUDE = "claude-opus-5-5"


def api_error(kind, status, message):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return kind(message, response=httpx2.Response(status, request=request), body=None)


class FakeAPI:
    """client.beta.messages.stream(**request) -> get_final_message(), like the SDK."""

    def __init__(self):
        self.requests, self.fail, self.gate = [], [], None
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    def answer(self, request):
        said = request["messages"][-1]["content"][-1]
        said = said.get("text") or said.get("content") or ""
        usage = SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_read_input_tokens=1000,
            cache_creation_input_tokens=0,
        )
        content, stop = [], "end_turn"
        if request.get("tools") and "tool please" in said:
            content.append(SimpleNamespace(type="text", text="Let me look."))
            content.append(
                SimpleNamespace(
                    type="tool_use",
                    id="toolu_1",
                    name=request["tools"][0]["name"],
                    input={"q": said},
                )
            )
            stop = "tool_use"
        elif "REFUSE" in said:
            stop = "refusal"
        else:
            content.append(SimpleNamespace(type="thinking", thinking="pondering"))
            content.append(SimpleNamespace(type="text", text=f"claude: {said}"))
        return SimpleNamespace(
            content=content,
            stop_reason=stop,
            usage=usage,
            stop_details=SimpleNamespace(category="cyber") if stop == "refusal" else None,
        )

    def stream(self, **request):
        api = self

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                api.requests.append(request)
                if api.gate is not None:
                    api.gate.wait(5)
                if api.fail:
                    raise api.fail.pop(0)
                return api.answer(request)

        return Stream()


@pytest.fixture
def setup(tmp_path):
    api = FakeAPI()
    settings = Settings(timeout_seconds=5, unavailable_seconds=0.2, patient_seconds=2)
    windmill = Windmill("http://windmill", "dhr", transport=httpx.MockTransport(windmill_stand_in))

    def connect(user, token):
        raise AssertionError("a Claude call must never log in to Blythe")

    gateway = Gateway(windmill, settings, tmp_path / "data", connect=connect, claude=api)
    client = TestClient(create_app(gateway))
    yield client, api, gateway
    for session in gateway.sessions.values():
        session.close()


def chat(client, token="tok-ks", **body):
    body = {"model": CLAUDE, "messages": [{"role": "user", "content": "hello"}], **body}
    return client.post(
        "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {token}"}
    )


def test_claude_models_are_listed_for_weknora_entries():
    for key in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
        listed = describe(key)
        assert listed["provider"] == "claude" and listed["gpus"] == 0
        assert listed["model"] == key and listed["context_window"] == 1_000_000
        assert listed["concurrency"] == 16


def test_a_call_goes_to_the_api_and_records_its_cost(setup):
    client, api, gateway = setup
    reply = chat(
        client,
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "hello"},
        ],
        temperature=0.2,
        max_tokens=500,
    )
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["model"] == CLAUDE
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "claude: hello"}
    assert body["usage"] == {"prompt_tokens": 1100, "completion_tokens": 20, "total_tokens": 1120}
    (request,) = api.requests
    assert request["model"] == CLAUDE and request["system"] == "Be brief."
    assert request["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
    assert request["max_tokens"] == 500 + 16000  # room for thinking
    assert request["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert request["output_config"] == {"effort": "medium"}
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["betas"] == BETAS and request["fallbacks"] == "default"
    assert "temperature" not in request  # current Claude models refuse it

    headers = {"Authorization": "Bearer tok-ks"}
    # 100 uncached at $4/M + 1000 cached at $0.20/M + 20 out at $20/M
    usage = client.get("/usage", headers=headers).json()
    assert usage["calls"] == 1 and usage["cost_usd"] == pytest.approx(0.0010)
    (call,) = client.get("/calls", headers=headers).json()["data"]
    assert call["model"] == CLAUDE and call["run_id"] == "claude-api"
    assert call["cost_usd"] == pytest.approx(0.0010)


def test_start_and_status_say_ready_at_once_with_a_key(setup, monkeypatch):
    client, api, gateway = setup
    headers = {"Authorization": "Bearer tok-ks"}
    started = client.post("/start", params={"model": CLAUDE}, headers=headers).json()
    assert started["job_state"] == "answering" and started["run_id"] == "claude-api"
    assert started["provider"] == "claude" and started["last_failure"] is None


def test_without_a_key_the_build_stops_with_the_reason(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    windmill = Windmill("http://windmill", "dhr", transport=httpx.MockTransport(windmill_stand_in))
    gateway = Gateway(windmill, Settings(), tmp_path / "data")
    client = TestClient(create_app(gateway))
    headers = {"Authorization": "Bearer tok-ks"}
    status = client.get(
        "/status", params={"model": CLAUDE, "refresh": "true"}, headers=headers
    ).json()
    assert status["run_id"] is None and "ANTHROPIC_API_KEY" in status["last_failure"]
    reply = chat(client)
    assert reply.status_code == 502 and "ANTHROPIC_API_KEY" in reply.text


def test_tools_round_trip_in_openai_shape(setup):
    client, api, gateway = setup
    tool = {
        "type": "function",
        "function": {"name": "search", "description": "Look up", "parameters": {"type": "object"}},
    }
    reply = chat(client, messages=[{"role": "user", "content": "tool please"}], tools=[tool])
    message = reply.json()["choices"][0]
    assert message["finish_reason"] == "tool_calls"
    (call,) = message["message"]["tool_calls"]
    assert call["id"] == "toolu_1" and call["function"]["name"] == "search"
    assert json.loads(call["function"]["arguments"]) == {"q": "tool please"}
    assert api.requests[0]["tools"] == [
        {"name": "search", "description": "Look up", "input_schema": {"type": "object"}}
    ]

    # The tool's answer goes back as a tool_result in a user turn.
    follow_up = [
        {"role": "user", "content": "tool please"},
        {"role": "assistant", "content": "Let me look.", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "found it"},
    ]
    assert chat(client, messages=follow_up, tools=[tool]).status_code == 200
    sent = api.requests[1]["messages"]
    assert [t["role"] for t in sent] == ["user", "assistant", "user"]
    assert sent[1]["content"][1] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "search",
        "input": {"q": "tool please"},
    }
    assert sent[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "found it"}
    ]


def test_json_schemas_use_structured_outputs_and_fall_back_to_words(setup):
    client, api, gateway = setup
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    response_format = {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}
    assert chat(client, response_format=response_format).status_code == 200
    assert api.requests[0]["output_config"]["format"] == {
        "type": "json_schema",
        "schema": {**schema, "additionalProperties": False},
    }
    # A schema the API won't take: asked again, in words.
    api.fail = [api_error(anthropic.BadRequestError, 400, "output_config.format: unsupported")]
    assert chat(client, response_format=response_format).status_code == 200
    retry = api.requests[-1]
    assert "format" not in retry["output_config"] and '"required": ["a"]' in retry["system"]
    # json_object: in words, never an empty closed schema.
    assert chat(client, response_format={"type": "json_object"}).status_code == 200
    assert "format" not in api.requests[-1]["output_config"]
    assert "one JSON object" in api.requests[-1]["system"]


def test_weknora_hears_model_unavailable_when_the_api_cannot_answer(setup):
    """Rate limits, overload, no credit, a refused key: not the call's fault, so WeKnora is
    told to send it again later (and pauses the model) instead of giving the work up."""
    client, api, gateway = setup
    key = gateway.keys.key("ks0610")
    gateway.keys.save_variables("ks0610", {"u/ks0610/blythe_username": "x"})
    problems = [
        api_error(anthropic.RateLimitError, 429, "rate limited"),
        api_error(anthropic.InternalServerError, 529, "overloaded"),
        api_error(anthropic.BadRequestError, 400, "Your credit balance is too low"),
        api_error(anthropic.AuthenticationError, 401, "invalid x-api-key"),
    ]
    for problem in problems:
        api.fail = [problem]
        reply = chat(client, token=key, messages=[{"role": "user", "content": str(problem)}])
        assert reply.status_code == 503, reply.text
        assert "narratrace_model_unavailable" in reply.text
    # Other callers get the error itself.
    api.fail = [api_error(anthropic.RateLimitError, 429, "rate limited")]
    assert chat(client).status_code == 502
    # A request Claude can't take is the caller's to fix: 400.
    api.fail = [api_error(anthropic.BadRequestError, 400, "messages: bad")]
    assert chat(client, messages=[{"role": "user", "content": "x"}]).status_code == 400
    api.fail = [api_error(anthropic.BadRequestError, 400, "prompt is too long: 2000000 tokens")]
    reply = chat(client, messages=[{"role": "user", "content": "long"}])
    assert reply.status_code == 400 and "context_length_exceeded" in reply.text


def test_weknora_s_resent_calls_are_not_paid_for_twice(setup):
    client, api, gateway = setup
    key = gateway.keys.key("ks0610")
    api.gate = threading.Event()
    replies = []
    threads = [
        threading.Thread(target=lambda: replies.append(chat(client, token=key))) for _ in range(3)
    ]
    for t in threads:
        t.start()
    while not api.requests:
        pass
    api.gate.set()
    for t in threads:
        t.join()
    assert [r.status_code for r in replies] == [200, 200, 200]
    assert len(api.requests) == 1
    assert chat(client, token=key).status_code == 200  # answered from the kept answer
    assert len(api.requests) == 1


def test_requests_claude_cannot_take_are_refused_clearly():
    settings = Settings()
    labels = {"id": "p", "messages": [{"role": "user", "content": "x"}], "labels": ["A", "B"]}
    with pytest.raises(RequestError, match="labels"):
        to_request(labels, CLAUDE, settings)
    prefill = {
        "id": "p",
        "messages": [{"role": "user", "content": "x"}, {"role": "assistant", "content": "{"}],
        "generate": {"max_tokens": 10},
    }
    with pytest.raises(RequestError, match="prefill"):
        to_request(prefill, CLAUDE, settings)


def test_refusals_are_errors_and_haiku_long_prompts_cost_more(setup):
    client, api, gateway = setup
    reply = chat(client, messages=[{"role": "user", "content": "REFUSE"}])
    assert reply.status_code == 502 and "declined" in reply.text
    from gateway.claude import cost

    usage = SimpleNamespace(
        input_tokens=200_000,
        output_tokens=1000,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )
    assert cost("claude-haiku-5-5", usage) == pytest.approx(0.1 + 0.0025)
    assert MODELS["claude-haiku-5-5"]["prices"]["long_above"] == 100_000


def test_build_logs_and_weknora_entries_name_the_claude_api():
    from f.dhr.llm import describe_gateway
    from f.dhr.weknora import WeKnora

    line = describe_gateway(
        {
            "provider": "claude",
            "model": CLAUDE,
            "run_id": "claude-api",
            "calls_with_the_job": 3,
            "calls_waiting_to_send": 2,
            "usage": {"calls": 40, "cost_usd": 1.234},
        }
    )
    assert line == (
        "model claude-opus-5-5 through the Claude API: 5 call(s) in progress; 40 calls"
        " answered in total, about $1.23 of API credit used by you so far"
    )
    assert "Anthropic's API" in WeKnora._describe(describe(CLAUDE))
    assert "Blythe" in WeKnora._describe(describe("qwen-27b-bf16-graphs"))
