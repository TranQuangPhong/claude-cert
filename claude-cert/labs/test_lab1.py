"""Offline tests for Lab 1: the real SDK on the fake API, so no key and no cost.

    python -m pytest test_lab1.py -q
"""

import json
import queue
import threading
import time
from types import SimpleNamespace

import httpx2
import pytest

import lab1
import lab1_fake
import lab1_queue
import lab1_tools
from lab1 import HANDOFF, Ticket, answer_ticket
from lab1_fake import DEMO, FakeAPI, error, reply, text, tool_use
from lab1_queue import RateLimits, TicketQueue

OPUS, FALLBACK = lab1.MODEL, lab1.FALLBACK_MODEL
OK = reply(text("Fine."))
LOOKUP = {"booking_code": "SB-1001", "last_name": "Novak"}
EMAIL = {"kind": "answer", "to": "novak@example.com", "subject": "s", "body": "b"}


@pytest.fixture(autouse=True)
def empty_outbox():
    lab1_tools.SENT.clear()


def run(*replies):
    """Answer one ticket with scripted replies. Return the answer and the request bodies."""
    api = FakeAPI({"Q": replies})
    result = answer_ticket(api.client, RateLimits(), Ticket("T-1", "Q"))
    assert api.scripts["Q"] == []  # every scripted reply was used
    return result, api.requests


# --- Documents and citations -----------------------------------------------------------------------


def test_one_document_per_section_and_one_block_per_rule():
    documents = lab1.DOCUMENTS
    assert len(documents) == 10
    assert all(document["citations"] == {"enabled": True} for document in documents)
    assert ["cache_control" in document for document in documents] == [False] * 9 + [True]

    group_rule = documents[1]["source"]["content"][3]["text"]  # two lines in policies.md
    assert group_rule.startswith("Group booking: 5 rooms or more")
    assert "the rules in section 3 do not apply to them" in group_rule


def test_citations_become_numbers_and_a_source_list():
    result, _ = run(
        reply(
            text("Check-in is at 15:00 ", (0, 0), (0, 0)),
            text("and parking costs $12. ", (6, 0), (0, 0)),
            text("Bye."),
        )
    )
    assert result.text == "Check-in is at 15:00 [1] and parking costs $12. [2] [1] Bye."
    assert result.sources == [
        "1. Check-in and check-out: Check-in starts at 15:00. Check-out is at 11:00.",
        "7. Parking, airport shuttle and luggage: Parking costs $12 per night. There are 40 places, "
        "given in order of arrival. They cannot be reserved.",
    ]


# --- One branch per stop reason --------------------------------------------------------------------


def test_tool_use_sends_all_results_in_one_message():
    asked = reply(
        tool_use("lookup_booking", **LOOKUP), tool_use("lookup_booking", booking_code="SB-9", last_name="X"),
        stop="tool_use",
    )  # fmt: skip
    result, requests = run(asked, OK)

    claude, ours = requests[1]["messages"][1:]
    assert [block["id"] for block in claude["content"]] == [block["tool_use_id"] for block in ours["content"]]
    assert ours["role"] == "user" and all(block["type"] == "tool_result" for block in ours["content"])
    assert json.loads(ours["content"][0]["content"])["rate"] == "flexible"
    assert (result.text, result.calls) == ("Fine.", 2)


def test_claude_is_told_when_a_tool_failed():
    bad, good = {**EMAIL, "to": "my wife"}, EMAIL
    result, requests = run(
        reply(tool_use("send_email", **bad), stop="tool_use"),
        reply(tool_use("send_email", **good), stop="tool_use"),
        OK,
    )
    assert [r["messages"][-1]["content"][0]["is_error"] for r in requests[1:]] == [True, False]
    assert result.emailed


def test_every_call_of_a_ticket_has_the_same_cached_prefix():
    _, requests = run(reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use"), OK)
    first, second = ((r["tools"], r["system"], r["messages"][0]) for r in requests)
    assert first == second


def test_max_tokens_is_raised_once_and_the_cut_off_part_is_dropped():
    result, requests = run(reply(text("Parking co"), stop="max_tokens"), OK)
    assert [r["max_tokens"] for r in requests] == [2_000, 8_000]
    assert requests[0]["messages"] == requests[1]["messages"]
    assert result.text == "Fine."


def test_max_tokens_never_runs_a_half_written_tool_call():
    run(reply(tool_use("send_email", **EMAIL), stop="max_tokens"), OK)
    assert lab1_tools.SENT == {}


def test_max_tokens_twice_goes_to_a_person():
    result, _ = run(reply(text("a"), stop="max_tokens"), reply(text("b"), stop="max_tokens"))
    assert (result.text, result.handoff) == (HANDOFF, "the answer is too long")


def test_full_context_window_clears_old_tool_results_on_the_server():
    one, two = tool_use("lookup_booking", **LOOKUP), tool_use("lookup_booking", **LOOKUP)
    result, requests = run(
        reply(one, stop="tool_use"),
        reply(one, two, stop="tool_use"),  # two results that Claude has not read yet: both must stay
        reply(stop="model_context_window_exceeded"),
        reply(one, two, tool_use("lookup_booking", **LOOKUP), stop="tool_use"),
        OK,
    )
    edits = [r.get("context_management", {"edits": [None]})["edits"][0] for r in requests]
    assert [edit and edit["keep"]["value"] for edit in edits] == [None, None, None, 2, 3]
    assert requests[2]["messages"] == requests[3]["messages"]  # our own history is not edited
    assert [r["max_tokens"] for r in requests] == [2_000] * 5  # more output room would not help
    assert result.text == "Fine."


def test_full_context_window_with_nothing_to_clear_goes_to_a_person():
    result, _ = run(
        reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use"), reply(stop="model_context_window_exceeded")
    )
    assert result.handoff == "the conversation is too long"


def test_full_context_window_twice_goes_to_a_person():
    lookup = reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use")
    full = reply(stop="model_context_window_exceeded")
    result, _ = run(lookup, lookup, full, full)
    assert result.handoff == "the conversation is too long"


def test_refusal_switches_model_and_stays_there():
    result, requests = run(
        reply(text("Half an ans"), stop="refusal", category="bio"),
        reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use"),
        OK,
    )
    assert [r["model"] for r in requests] == [OPUS, FALLBACK, FALLBACK]
    assert len(requests[1]["messages"]) == 1  # the refused half answer is not sent on
    assert result.text == "Fine."
    # 50 input + 5,000 cache read + 150 output tokens per call: one at Opus 5.5 prices, two at Opus 4.8 prices
    assert result.cost == pytest.approx(0.0042 + 2 * 0.0065)


@pytest.mark.parametrize(
    "replies, reason",
    [
        ([reply(stop="refusal", category="bio"), reply(stop="refusal", category="bio")], "both models refused (bio)"),
        ([reply(stop="refusal", category="reasoning_extraction")], "refused: our prompt must change"),
        ([reply()], "empty answer"),
        ([reply(text("?"), stop="something_new")], "unknown stop reason something_new"),
        ([reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use")] * 8, "no answer after 8 calls"),
        ([error(400, "invalid_request_error")], "BadRequestError 400 invalid_request_error"),
    ],
)
def test_goes_to_a_person(replies, reason):
    result, _ = run(*replies)
    assert result.text == HANDOFF
    assert result.handoff.startswith(reason)


def test_the_last_call_does_not_send_an_email_that_claude_cannot_confirm():
    lookups = [reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use")] * 7
    result, _ = run(*lookups, reply(tool_use("send_email", **EMAIL), stop="tool_use"))
    assert result.handoff == "no answer after 8 calls"
    assert lab1_tools.SENT == {}


def test_pause_turn_continues_the_same_turn():
    result, requests = run(reply(text("Let me look"), stop="pause_turn"), OK)
    assert [message["role"] for message in requests[1]["messages"]] == ["user", "assistant"]
    assert result.text == "Fine."


# --- Tools -----------------------------------------------------------------------------------------


def test_tool_schemas_are_strict_and_complete():
    for tool in lab1_tools.TOOLS:
        schema = tool["input_schema"]
        assert tool["strict"] is True and schema["additionalProperties"] is False
        assert schema["required"] == list(schema["properties"])
    kinds = lab1_tools.TOOLS[1]["input_schema"]["properties"]["kind"]["enum"]
    assert kinds == ["answer", "booking_summary"]


def test_wrong_name_and_wrong_code_look_the_same():
    wrong_name = lab1_tools.run_tool("T-1", "lookup_booking", {"booking_code": "SB-1001", "last_name": "Lee"})
    wrong_code = lab1_tools.run_tool("T-1", "lookup_booking", {"booking_code": "SB-9999", "last_name": "Lee"})
    assert wrong_name == wrong_code == ("No booking found for this code and last name.", False)


def test_lookup_ignores_case_and_spaces():
    booking, _ = lab1_tools.run_tool("T-1", "lookup_booking", {"booking_code": " sb-1001", "last_name": "NOVAK "})
    assert json.loads(booking)["email"] == "novak@example.com"


def test_email_is_sent_once_per_ticket_and_kind():
    def send(ticket_id, **changes):
        return lab1_tools.run_tool(ticket_id, "send_email", {**EMAIL, **changes})[0]

    assert send("T-1") == "Sent to novak@example.com."
    assert send("T-1", body="other words").startswith("Already sent")
    assert send("T-1", to="other@example.com").startswith("Already sent to novak@example.com")
    assert send("T-1", kind="booking_summary").startswith("Sent")
    assert send("T-2").startswith("Sent")
    assert len(lab1_tools.SENT) == 3


def test_tool_problems_go_back_to_claude_as_errors(monkeypatch):
    assert lab1_tools.run_tool("T-1", "send_email", {**EMAIL, "to": "my wife"})[1] is True
    assert lab1_tools.SENT == {}
    assert lab1_tools.run_tool("T-1", "drop_table", {}) == ("There is no tool named drop_table.", True)

    monkeypatch.setattr(lab1_tools, "lookup_booking", lambda **args: 1 / 0)
    message, is_error = lab1_tools.run_tool("T-1", "lookup_booking", LOOKUP)
    assert is_error and "ZeroDivisionError" not in message and "division" not in message


# --- Rate limits, on a fake clock ------------------------------------------------------------------


class Clock:
    """Replaces the time module: sleeping takes no real time."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(lab1_queue, "time", clock)
    return clock


def call(*replies):
    """One RateLimits.call() against scripted replies. Return the limits, the statuses and the error, if any."""
    api, limits, problem = FakeAPI({"Q": replies}), RateLimits(), None
    try:
        lab1.call_claude(
            api.client, limits, OPUS, max_tokens=10,
            messages=[{"role": "user", "content": [{"type": "text", "text": "Q"}]}],
        )  # fmt: skip
    except Exception as err:
        problem = err
    return limits, api.statuses, problem


def too_many(seconds="7", **kwargs):
    return error(429, "rate_limit_error", headers={"retry-after": seconds} if seconds else None, **kwargs)


def test_429_waits_as_long_as_the_server_says(clock):
    _, statuses, problem = call(too_many("7"), OK)
    assert (statuses, problem, clock.now) == ([429, 200], None, 7)


def test_429_stops_every_worker_then_lets_them_go_one_by_one(clock):
    limits = RateLimits()
    limits.slow_down(OPUS, 5)
    times = []
    for _ in range(3):
        limits.wait_for_turn(OPUS)
        times.append(clock.now)
    assert times == [5, 6, 7]


def test_calls_go_in_the_order_they_came(clock):
    limits, order = RateLimits(), []
    limits.slow_down(OPUS, 0)  # one slot per second

    def newcomer_while_asleep(seconds, sleep=clock.sleep):
        clock.sleep = sleep  # only once
        limits.wait_for_turn(OPUS)  # arrives while the first one sleeps...
        order.append(("new", clock.now))

    limits.wait_for_turn(OPUS)  # slot 0
    slot = limits.next_slot[OPUS]
    clock.sleep = newcomer_while_asleep
    limits.wait_for_turn(OPUS)
    assert slot == 1 and order == [("new", 2)]  # ...and gets slot 2, because slot 1 was booked


def test_a_429_also_stops_calls_that_already_have_a_slot(clock):
    limits, sleep = RateLimits(), clock.sleep

    def and_then_a_429(seconds):
        clock.sleep = sleep  # only once
        sleep(seconds)
        limits.slow_down(OPUS, 30)

    clock.sleep = and_then_a_429
    limits.wait_for_turn(OPUS)  # its slot was at 0, but the new pause ends at 30
    assert clock.now == 30


def test_the_last_failed_attempt_still_warns_the_others(clock):
    limits, _, _ = call(*[too_many("30")] * 4)
    assert clock.now == 90  # waited after attempts 1, 2 and 3
    limits.wait_for_turn(OPUS)
    assert clock.now == 120


def test_429_on_one_model_does_not_stop_the_other(clock):
    limits = RateLimits()
    limits.slow_down(OPUS, 5)
    limits.wait_for_turn(FALLBACK)
    assert clock.now == 0


def test_a_shorter_wait_never_replaces_a_longer_one(clock):
    limits = RateLimits()
    limits.slow_down(OPUS, 60)
    limits.slow_down(OPUS, 1)
    limits.wait_for_turn(OPUS)
    assert clock.now == 60


def test_full_speed_comes_back_step_by_step(clock):
    limits = RateLimits()
    limits.slow_down(OPUS, 0)
    gaps = []
    for _ in range(5):
        limits.learn(OPUS, {})
        gaps.append(limits.gap[OPUS])
    assert gaps == [0.5, 0.25, 0.125, 0.0625, 0.0]


def test_spend_cap_429_is_not_retried(clock):
    limits, statuses, problem = call(too_many(None, code="enforced_spend_limit_reached"))
    assert statuses == [429] and problem.status_code == 429 and clock.now == 0
    assert limits.gap[OPUS] == 0  # going slower would not help either


def test_server_error_is_retried_but_slows_down_nobody_else(clock):
    limits, statuses, problem = call(error(529, "overloaded_error", headers={"retry-after": "3"}), OK)
    assert (statuses, problem, clock.now) == ([529, 200], None, 3)
    assert limits.gap[OPUS] == 0 and limits.paused_until[OPUS] == 0


def test_gives_up_after_four_attempts(clock):
    _, statuses, problem = call(*[too_many("1")] * 4)
    assert statuses == [429] * 4 and problem.status_code == 429


@pytest.mark.parametrize("requests_left, tokens_left, wait", [(90, 100, 0), (20, 90, 0), (90, 5, 9), (0, 5, 12)])
def test_background_jobs_wait_until_the_reserve_is_back(clock, requests_left, tokens_left, wait):
    limits = RateLimits(refill_seconds=60)
    limits.learn(
        OPUS,
        {
            "anthropic-ratelimit-requests-limit": "100",
            "anthropic-ratelimit-requests-remaining": str(requests_left),
            "anthropic-ratelimit-input-tokens-limit": "100",
            "anthropic-ratelimit-input-tokens-remaining": str(tokens_left),
        },
    )
    assert limits.background_wait(OPUS) == pytest.approx(wait)


def test_background_wait_uses_every_limit_the_refill_time_and_the_pause(clock):
    def headers(kind):
        return {f"anthropic-ratelimit-{kind}-limit": "100", f"anthropic-ratelimit-{kind}-remaining": "0"}

    limits = RateLimits(refill_seconds=10)
    limits.learn(OPUS, headers("output-tokens"))
    assert limits.background_wait(OPUS) == pytest.approx(2)
    limits.slow_down(OPUS, 5)
    assert limits.background_wait(OPUS) == pytest.approx(5)


# --- The queue, with real threads ------------------------------------------------------------------


def job(name, guest=True):
    return SimpleNamespace(name=name, guest=guest)


def test_guests_go_before_background_jobs():
    started, gate, order = threading.Event(), threading.Event(), []

    def handle(ticket):
        started.set()
        gate.wait(5)
        order.append(ticket.name)

    tickets = TicketQueue(handle, RateLimits(), OPUS, workers=1)
    futures = [tickets.submit(job("first"))]
    assert started.wait(5)  # the only worker is busy now, so the next ones have to wait in line
    futures += [tickets.submit(job("website", guest=False))]
    futures += [tickets.submit(job(name)) for name in ("guest 1", "guest 2", "guest 3")]
    gate.set()
    for future in futures:
        future.result(5)
    assert order == ["first", "guest 1", "guest 2", "guest 3", "website"]


def test_close_stops_the_workers():
    before = set(threading.enumerate())
    tickets = TicketQueue(lambda ticket: None, RateLimits(), OPUS, workers=2)
    workers = set(threading.enumerate()) - before
    assert len(workers) == 2
    tickets.close()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()


def test_waiting_background_jobs_do_not_block_a_guest():
    limits, order = RateLimits(), []
    limits.background_at[OPUS] = time.monotonic() + 0.4  # no room for background jobs yet
    tickets = TicketQueue(lambda ticket: order.append(ticket.name), limits, OPUS, workers=2)
    background = [tickets.submit(job(name, guest=False)) for name in ("a", "b", "c")]
    time.sleep(0.05)
    tickets.submit(job("guest")).result(0.2)  # answered at once, although background jobs wait for the limit
    assert order == ["guest"]
    tickets.close()  # they still run, after the wait
    for future in background:
        future.result(5)
    assert time.monotonic() >= limits.background_at[OPUS]


def test_a_full_line_says_no_at_once_and_each_line_has_its_own_maximum():
    gate = threading.Event()
    tickets = TicketQueue(lambda ticket: gate.wait(5), RateLimits(), OPUS, workers=0, max_waiting=2)
    for _ in range(2):
        tickets.submit(job("website", guest=False))
    with pytest.raises(queue.Full):
        tickets.submit(job("website", guest=False))
    tickets.submit(job("guest"))  # still welcome


def test_a_crash_in_one_ticket_does_not_kill_the_worker():
    tickets = TicketQueue(lambda ticket: 1 / ticket.name, RateLimits(), OPUS, workers=1)
    bad, good = tickets.submit(job(0)), tickets.submit(job(2))
    assert isinstance(bad.exception(5), ZeroDivisionError)
    assert good.result(5) == 0.5


# --- Everything together ---------------------------------------------------------------------------


def test_429_in_the_middle_of_a_ticket_does_not_send_the_email_twice():
    result, requests = run(reply(tool_use("send_email", **EMAIL), stop="tool_use"), too_many("0.01"), OK)
    sends = [r for r in requests if len(r["messages"]) == 1]
    assert len(sends) == 1  # the ticket did not start again from the top: only the failed call was repeated
    assert requests[1] == requests[2]
    assert result.text == "Fine." and len(lab1_tools.SENT) == 1


def test_three_workers_against_a_real_rate_limit():
    questions = [f"Q{number}" for number in range(6)]
    api = FakeAPI({question: [OK] for question in questions}, limit=3, refill_seconds=3, latency=0.01)
    limits = RateLimits(api.refill_seconds)
    tickets = TicketQueue(lambda ticket: answer_ticket(api.client, limits, ticket), limits, OPUS, workers=3)
    futures = [tickets.submit(Ticket(question, question)) for question in questions]
    assert [future.result(20).text for future in futures] == ["Fine."] * 6
    assert api.statuses.count(200) == 6 and api.statuses.count(429) >= 1


def test_no_ticket_is_lost_when_the_limit_is_tight(monkeypatch):
    """A real bug of the first version: after a 429, waiting calls raced for the next slot. Under steady load some lost
    4 times in a row and their ticket went to a person, although the API had room."""

    class FastClock:  # 20 times faster than real time
        monotonic = staticmethod(lambda: time.monotonic() * 20)
        sleep = staticmethod(lambda seconds: time.sleep(max(0, seconds) / 20))

    monkeypatch.setattr(lab1_queue, "time", FastClock)
    monkeypatch.setattr(lab1_fake, "time", FastClock)
    lookup = reply(tool_use("lookup_booking", **LOOKUP), stop="tool_use")
    questions = [f"Q{number}" for number in range(40)]
    api = FakeAPI({question: [lookup, lookup, OK] for question in questions}, limit=6, refill_seconds=6, latency=0.3)
    limits = RateLimits(api.refill_seconds)
    tickets = TicketQueue(
        lambda ticket: answer_ticket(api.client, limits, ticket), limits, OPUS, workers=3, max_waiting=40
    )
    futures = [tickets.submit(Ticket(question, question)) for question in questions]
    assert [future.result(60).handoff for future in futures] == [""] * 40


def test_the_fake_api_rejects_a_missing_tool_result():
    asked = {"role": "assistant", "content": [tool_use("lookup_booking", **LOOKUP)]}
    assert lab1_fake.missing_tool_result([{"role": "user", "content": []}, asked])


def test_the_demo_prints_every_ticket(monkeypatch, capsys):
    monkeypatch.setattr(lab1_fake, "demo", lambda: FakeAPI(DEMO))  # without the rate limit, so it is fast
    assert lab1.main(["--fake"]) == 0
    out = capsys.readouterr().out
    assert all(question in out for question in DEMO)
    assert "NEEDS A PERSON" not in out
    assert "[1] 2. Rates and booking types: Group booking: 5 rooms or more" in out
    assert out.count("no policy cited") == 1  # the pool chemicals


def test_a_bug_in_one_ticket_still_prints_the_others(monkeypatch, capsys):
    monkeypatch.setattr(lab1_fake, "demo", lambda: FakeAPI({"Bad": [], "Good": [OK]}))
    monkeypatch.setattr(lab1_fake, "DEMO", ["Bad", "Good"])
    real = lab1.answer_ticket
    monkeypatch.setattr(lab1, "answer_ticket", lambda c, l, t: 1 / 0 if t.text == "Bad" else real(c, l, t))
    assert lab1.main(["--fake"]) == 0
    out = capsys.readouterr().out
    assert "a bug in our code" in out and "Fine." in out


def test_background_tickets_and_a_full_queue(monkeypatch, capsys):
    submitted = []

    class FullQueue:
        def __init__(self, *args, **options): ...
        def close(self): ...

        def submit(self, ticket):
            submitted.append((ticket.text, ticket.guest))
            raise queue.Full

    monkeypatch.setattr(lab1, "TicketQueue", FullQueue)
    monkeypatch.setattr(lab1_fake, "DEMO", {"Background: a": [], "b": []})
    assert lab1.main(["--fake"]) == 0
    assert submitted == [("Background: a", False), ("b", True)]
    out = capsys.readouterr().out
    assert out.count(lab1.BUSY) == out.count("NEEDS A PERSON: the queue was full") == 2


def test_an_answer_is_given_before_the_later_tickets_are_done(monkeypatch):
    release = threading.Event()

    def slow_second(client, limits, ticket):
        if ticket.id == "T-2":
            release.wait(5)
        return lab1.Answer(ticket.id)

    monkeypatch.setattr(lab1, "answer_ticket", slow_second)
    answers = lab1.answer_all(None, RateLimits(), [Ticket("T-1", "Q"), Ticket("T-2", "Q")])
    assert next(answers).text == "T-1"  # T-2 is still running
    release.set()
    assert next(answers).text == "T-2"


def test_without_credentials_it_explains_what_to_do(monkeypatch, capsys):
    nobody = SimpleNamespace(api_key=None, auth_token=None, credentials=None)
    monkeypatch.setattr(lab1.anthropic, "Anthropic", lambda **options: nobody)
    assert lab1.main([]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err
