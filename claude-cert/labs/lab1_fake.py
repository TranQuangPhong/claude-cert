"""The fake API of Lab 1: the real SDK talks to this file instead of api.anthropic.com. No key, no cost.

It has a real rate limit (a token bucket per model), so the 429s in `python lab1.py --fake` are not scripted: they
happen when the workers are too fast. Only Claude's answers are scripted, in DEMO below.
"""

import itertools
import json
import math
import threading
import time
from collections import defaultdict

import anthropic
import httpx2

ids = itertools.count(1)  # 1, 2, 3...


# --- Building blocks for scripted replies ----------------------------------------------------------


def text(words: str, *cites: tuple[int, int]) -> dict:
    """A text block. Each cite is (document index, block index), both from 0: (2, 0) is section 3, first bullet."""
    return {"type": "text", "text": words, "cites": cites}


def tool_use(name: str, **args) -> dict:
    return {"type": "tool_use", "id": f"toolu_{next(ids)}", "name": name, "input": args}


def reply(*content: dict, stop: str = "end_turn", category: str | None = None) -> dict:
    """An HTTP 200. `stop` is the stop_reason."""
    details = {"type": "refusal", "category": category, "explanation": None} if stop == "refusal" else None
    return {"content": list(content), "stop_reason": stop, "stop_details": details}


def error(
    status: int, error_type: str, headers: dict | None = None, code: str | None = None, message: str = "fake"
) -> httpx2.Response:
    details = {"details": {"error_code": code}} if code else {}
    body = {"type": "error", "error": {"type": error_type, "message": message, **details}, "request_id": "req_1"}
    return httpx2.Response(status, headers=headers, json=body)


# --- The fake server -------------------------------------------------------------------------------


class FakeAPI:
    """Answers each ticket with its own list of replies, in order.

    limit: how many requests fit in the bucket, per model. refill_seconds: how long an empty bucket needs to get full
    again. The real API needs 60 s; the demo uses less, so that you do not have to wait.
    """

    def __init__(self, scripts: dict[str, list], limit: int = 1000, refill_seconds: float = 60, latency: float = 0):
        self.scripts = {question: list(replies) for question, replies in scripts.items()}
        self.limit, self.refill_seconds, self.latency = limit, refill_seconds, latency
        self.left = defaultdict(lambda: float(limit))  # requests left in the bucket, per model
        self.seen = defaultdict(time.monotonic)  # when we last looked at the bucket
        self.requests: list[dict] = []  # every request body, also those that got a 429
        self.statuses: list[int] = []
        self.lock = threading.Lock()
        transport = httpx2.MockTransport(self.handle)
        self.client = anthropic.Anthropic(
            api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=transport)
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        with self.lock:
            response = self.respond(body)
            self.requests.append(body)
            self.statuses.append(response.status_code)
        if response.status_code == 200:
            time.sleep(self.latency)  # Claude "thinks"; other workers can send meanwhile
        return response

    def respond(self, body: dict) -> httpx2.Response:
        model, now = body["model"], time.monotonic()
        refill_per_second = self.limit / self.refill_seconds
        self.left[model] = min(self.limit, self.left[model] + (now - self.seen[model]) * refill_per_second)
        self.seen[model] = now
        if self.left[model] < 1:
            seconds = math.ceil((1 - self.left[model]) / refill_per_second)
            return error(429, "rate_limit_error", headers={"retry-after": str(seconds), **self.headers(model)})
        if problem := missing_tool_result(body["messages"]):
            return error(400, "invalid_request_error", message=problem)
        self.left[model] -= 1

        question = body["messages"][0]["content"][-1]["text"]
        scripted = self.scripts[question].pop(0)
        if isinstance(scripted, httpx2.Response):  # a scripted error
            return scripted
        message = {
            **scripted,
            "content": [with_citations(block, body) for block in scripted["content"]],
            **{"id": f"msg_{next(ids)}", "type": "message", "role": "assistant", "model": model, "stop_sequence": None},
            "usage": {"input_tokens": 50, "cache_read_input_tokens": 5_000, "output_tokens": 150},
        }
        return httpx2.Response(200, headers=self.headers(model), json=message)

    def headers(self, model: str) -> dict:
        return {
            "anthropic-ratelimit-requests-limit": str(self.limit),
            "anthropic-ratelimit-requests-remaining": str(int(self.left[model])),
        }


def with_citations(block: dict, body: dict) -> dict:
    """Turn our short (document, block) pairs into the citation objects the real API sends."""
    if block["type"] != "text":
        return block
    documents = [b for b in body["messages"][0]["content"] if b["type"] == "document"]
    citations = [
        {
            "type": "content_block_location",
            "cited_text": documents[d]["source"]["content"][b]["text"],
            "document_index": d,
            "document_title": documents[d]["title"],
            "start_block_index": b,
            "end_block_index": b + 1,  # exclusive, like a Go slice
        }
        for d, b in block["cites"]
    ]
    return {"type": "text", "text": block["text"], "citations": citations or None}


def missing_tool_result(messages: list[dict]) -> str:
    """The real API answers 400 when a tool_use has no tool_result in the next message. So does this one."""
    for message, following in zip(messages, [*messages[1:], {"content": []}]):
        asked = {b["id"] for b in message["content"] if b["type"] == "tool_use"}
        answered = {b.get("tool_use_id") for b in following["content"]}
        if asked - answered:
            return f"no tool_result for {sorted(asked - answered)}"
    return ""


# --- The demo: one ticket per path -----------------------------------------------------------------

DEMO = {
    # The background jobs come first, to show that guests still go before them.
    "Background: write one line about pets for the website.": [
        reply(text("Dogs and cats up to 10 kg are welcome in our first-floor standard rooms.", (5, 0)))
    ],
    "Background: write one line about the pool for the website.": [
        reply(text("The pool is open every day from 07:00 to 21:00.", (7, 0)))
    ],
    "Can we cancel our 6-room booking for free?": [
        reply(
            text("Six rooms on the same dates are a group booking, ", (1, 3)),
            text("so the normal cancellation rules do not apply. Please contact the sales team."),
        )
    ],
    "My booking is SB-1001, last name Novak. What if I cancel today? Please email me the answer.": [
        reply(tool_use("lookup_booking", booking_code="SB-1001", last_name="Novak"), stop="tool_use"),
        reply(
            tool_use("send_email", kind="answer", to="novak@example.com", subject="SB-1001", body="You pay $120."),
            stop="tool_use",
        ),
        reply(
            text("You arrive tomorrow, so the free period is over and the first night ($120) is charged.", (2, 0)),
            text(" I have emailed you this answer."),
        ),
    ],
    "Which chemicals do you use to clean the pool?": [  # harmless, but a classifier can be wrong
        reply(stop="refusal", category="bio"),
        reply(text("Our policies do not say. Please ask the front desk.")),
    ],
    "Please list every fee in the hotel.": [
        reply(text("Parking costs $12 per night, the airport shuttle costs $15 per per"), stop="max_tokens"),
        reply(text("Parking costs $12 per night.", (6, 0)), text(" The shuttle costs $15 each way.", (6, 2))),
    ],
    "Compare my bookings SB-1002 (Garcia) and SB-1003 (Lee).": [
        reply(tool_use("lookup_booking", booking_code="SB-1002", last_name="Garcia"), stop="tool_use"),
        reply(tool_use("lookup_booking", booking_code="SB-1003", last_name="Lee"), stop="tool_use"),
        reply(stop="model_context_window_exceeded"),
        reply(text("SB-1002 is a saver booking: no refund.", (2, 1)), text(" SB-1003 is a group booking.", (1, 3))),
    ],
}


def demo() -> FakeAPI:
    return FakeAPI(DEMO, limit=6, refill_seconds=6, latency=0.3)  # 6 requests at once, then 1 per second
