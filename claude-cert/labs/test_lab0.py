"""Offline tests: the real SDK on a fake transport, so no key and no cost.

    python -m pytest -q        # add -s to see the streamed answers and the retry lines
"""

import json

import anthropic
import httpx2
import pytest

import lab0

MODEL = "claude-opus-5-5"


def sse(*events: dict) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def start(**usage) -> dict:
    usage = {"input_tokens": 20, "output_tokens": 1, **usage}
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": []}
    return {"type": "message_start", "message": {**message, "stop_reason": None, "stop_sequence": None, "usage": usage}}


BLOCK = {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
TEXT = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Yes, for free."}}
END = [
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 100}},
    {"type": "message_stop"},
]


def ok(**usage) -> httpx2.Response:
    return stream_of(start(**usage), BLOCK, TEXT, *END)


def stream_of(*events: dict) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*events))


def fail(status: int, error_type: str, headers: dict | None = None, **error) -> httpx2.Response:
    body = {"type": "error", "error": {"type": error_type, "message": "fake", **error}, "request_id": "req_1"}
    return httpx2.Response(status, headers=headers, json=body)


def error_event(error_type: str, **error) -> dict:
    return {"type": "error", "error": {"type": error_type, "message": "fake", **error}}


class DroppedStream(httpx2.SyncByteStream):
    def __iter__(self):
        yield sse(start())
        raise httpx2.ReadError("connection reset")


class FakeAPI:
    """Gives back the scripted replies in order and keeps the request bodies."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        transport = httpx2.MockTransport(self.handle)
        self.client = anthropic.Anthropic(
            api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=transport)
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ask(self):
        return lab0.ask(self.client, MODEL, lab0.build_system(), "Can I cancel?")


@pytest.fixture(autouse=True)
def waits(monkeypatch) -> list[float]:
    """Record the waits instead of sleeping."""
    recorded: list[float] = []
    monkeypatch.setattr(lab0.time, "sleep", recorded.append)
    return recorded


@pytest.mark.parametrize(
    "failure",
    [
        fail(429, "rate_limit_error"),
        fail(500, "api_error"),
        fail(529, "overloaded_error"),
        httpx2.ConnectError("no network"),
        httpx2.ReadTimeout("slow"),
        fail(408, "timeout_error"),
        fail(409, "conflict_error"),
        fail(400, "invalid_request_error", headers={"x-should-retry": "true"}),
        stream_of(start(), error_event("overloaded_error")),
        stream_of(start(), error_event("rate_limit_error")),
        stream_of(start(), error_event("api_error")),
        stream_of(start(), error_event("timeout_error")),
        httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=DroppedStream()),
        stream_of(start()),
    ],
    ids=[
        *["429", "500", "529", "no-network", "timeout", "408", "409", "server-says-yes"],
        *["529-inside-stream", "429-inside-stream", "500-inside-stream", "504-inside-stream"],
        *["dropped-mid-stream", "closed-early"],
    ],
)
def test_temporary_failure_is_retried(failure):
    api = FakeAPI(failure, ok())
    assert api.ask().stop_reason == "end_turn"
    assert len(api.requests) == 2


@pytest.mark.parametrize(
    "failure",
    [
        fail(400, "invalid_request_error"),
        fail(401, "authentication_error"),
        fail(404, "not_found_error"),
        fail(429, "rate_limit_error", details={"error_code": "enforced_spend_limit_reached"}),
        fail(500, "api_error", headers={"x-should-retry": "false"}),
        stream_of(start(), error_event("rate_limit_error", details={"error_code": "enforced_spend_limit_reached"})),
        stream_of(start(), error_event("invalid_request_error")),
        stream_of(start(), BLOCK, TEXT, error_event("overloaded_error")),
    ],
    ids=[
        *["400", "401", "404", "429-spend-cap", "500-server-says-no"],
        *["spend-cap-inside-stream", "400-inside-stream", "529-after-text"],
    ],
)
def test_permanent_failure_is_not_retried(failure):
    api = FakeAPI(failure, ok())
    with pytest.raises(anthropic.APIStatusError):
        api.ask()
    assert len(api.requests) == 1


def test_half_an_answer_is_not_a_success():
    api = FakeAPI(stream_of(start(), BLOCK, TEXT), ok())
    with pytest.raises(httpx2.RemoteProtocolError):
        api.ask()
    assert len(api.requests) == 1


@pytest.mark.parametrize("header, expected", [("7", 7.0), ("0", 0.5), ("-3", 0.5), ("soon", 0.5)])
def test_waits_as_long_as_retry_after_says(waits, monkeypatch, header, expected):
    monkeypatch.setattr(lab0.random, "uniform", lambda low, high: high)  # no jitter
    FakeAPI(fail(429, "rate_limit_error", headers={"retry-after": header}), ok()).ask()
    assert waits == [expected]


def test_backs_off_then_gives_up(waits, monkeypatch):
    monkeypatch.setattr(lab0.random, "uniform", lambda low, high: high)  # no jitter
    api = FakeAPI(*[fail(529, "overloaded_error") for _ in range(10)])
    with pytest.raises(anthropic.OverloadedError):
        api.ask()
    assert len(api.requests) == lab0.MAX_ATTEMPTS
    assert waits == [0.5, 1, 2]


def test_cost_per_token_kind():
    usage = anthropic.types.Usage(
        input_tokens=1_000, cache_creation_input_tokens=2_000, cache_read_input_tokens=10_000, output_tokens=500
    )
    real, uncached = lab0.cost(usage, lab0.PRICES[MODEL])
    assert real == pytest.approx(0.004 + 0.010 + 0.002 + 0.010)  # input + write + read + output
    assert uncached == pytest.approx(0.052 + 0.010)


def test_second_call_sends_the_same_prefix_and_reports_the_cache_read(capsys):
    api = FakeAPI(ok(cache_creation_input_tokens=2_000), ok(cache_read_input_tokens=2_000))
    assert lab0.main(["Question one?", "Question two?"], client=api.client) == 0

    first, second = api.requests
    assert first["system"] == second["system"]
    assert first["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert len(first["system"][0]["text"]) > 5_000  # far above the 512-token cache minimum
    assert first["messages"] != second["messages"]

    out = capsys.readouterr().out
    assert out.count("Yes, for free.") == 2
    assert "cache_creation_input_tokens 2,000 | cache_read_input_tokens 0" in out
    assert "cache_creation_input_tokens 0 | cache_read_input_tokens 2,000" in out
    # call 1: 20 input + 2,000 written + 100 output; call 2: 20 input + 2,000 read + 100 output
    assert "cost $0.012080 (without cache: $0.010080)" in out
    assert "cost $0.002480 (without cache: $0.010080)" in out


@pytest.mark.parametrize("reason, note", [("max_tokens", "answer is incomplete"), ("refusal", "ignore any text")])
def test_unfinished_answer_is_flagged(capsys, reason, note):
    stop = {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 5}}
    api = FakeAPI(stream_of(start(), BLOCK, TEXT, END[0], stop, END[2]))
    assert lab0.main(["Question?"], client=api.client) == 0
    assert note in capsys.readouterr().out
