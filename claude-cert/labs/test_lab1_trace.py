"""Offline tests for Lab 1 part 2. SPOILERS for the two incidents: diagnose them first.

    python -m pytest test_lab1_trace.py -q
"""

import json
import re

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import lab1
import lab1_fake
import lab1_incident
import lab1_tools
import lab1_trace
from lab1 import Ticket, answer_ticket
from lab1_fake import FakeAPI, error, reply, text, tool_use
from lab1_queue import RateLimits

OK = reply(text("Fine.", (2, 0)))
LOOKUP = reply(tool_use("lookup_booking", booking_code="SB-1001", last_name="Novak"), stop="tool_use")


@pytest.fixture(autouse=True)
def fresh_data(monkeypatch):
    """The incidents break module variables; this puts them back after each test."""
    lab1_tools.SENT.clear()
    monkeypatch.setattr(lab1_tools, "COPIED_ON", lab1_tools.COPIED_ON)
    monkeypatch.setitem(lab1_tools.BOOKINGS, "SB-1001", dict(lab1_tools.BOOKINGS["SB-1001"]))
    monkeypatch.setattr(lab1, "DOCUMENTS", lab1.DOCUMENTS)


@pytest.fixture(scope="session")
def provider():
    provider = TracerProvider()
    trace.set_tracer_provider(provider)  # OpenTelemetry allows this only once per program
    return provider


@pytest.fixture
def spans(provider):
    """Answer one ticket with scripted replies and return its spans, in the order in which they started."""

    def run(*replies):
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        answer_ticket(FakeAPI({"Q": replies}).client, RateLimits(0.01), Ticket("T-1", "Q"))
        return sorted(exporter.get_finished_spans(), key=lambda span: span.start_time)

    return run


def test_one_trace_per_ticket_with_the_sdk_spans_inside(spans):
    root, *children = spans(error(500, "api_error"), LOOKUP, OK)
    assert [span.name for span in (root, *children)] == [
        "invoke_agent support_assistant",
        "anthropic.messages.create",  # the 500
        "anthropic.messages.create",
        "execute_tool lookup_booking",
        "anthropic.messages.create",
    ]
    assert root.parent is None
    assert all(child.parent.span_id == root.context.span_id for child in children)
    assert [child.status.status_code.name for child in children] == ["ERROR", "OK", "UNSET", "OK"]
    assert root.attributes["hotel.outcome"] == "answered"
    assert root.attributes["hotel.sources"] == ("3. Cancellation and changes",)
    assert root.attributes["hotel.calls"] == 2  # answers, not attempts
    assert root.attributes["hotel.cost_usd"] == pytest.approx(2 * 0.0042)
    assert root.attributes["hotel.email_sent"] is False
    assert children[2].attributes["gen_ai.tool.name"] == "lookup_booking"


def test_the_trace_says_that_an_email_went_out(spans):
    good = tool_use("send_email", kind="answer", to="novak@example.com", subject="s", body="b")
    assert spans(reply(good, stop="tool_use"), OK)[0].attributes["hotel.email_sent"] is True


def test_a_refusal_is_not_an_error_but_the_trace_shows_it(spans):
    root, refused, answered = spans(reply(stop="refusal", category="bio"), OK)
    assert refused.status.status_code.name == "OK"
    assert refused.attributes["anthropic.message.stop_reason"] == "refusal"
    assert root.attributes["hotel.refusal.category"] == "bio"


def test_a_handoff_says_why(spans):
    root, *_ = spans(error(400, "invalid_request_error"))
    assert root.attributes["hotel.outcome"] == "handed_off"
    assert root.attributes["hotel.handoff.reason"].startswith("BadRequestError 400")


def test_a_failed_tool_is_an_error_span(spans):
    bad = tool_use("send_email", kind="answer", to="my wife", subject="s", body="b")
    tool = spans(reply(bad, stop="tool_use"), OK)[2]
    assert (tool.status.status_code.name, tool.attributes["error.type"]) == ("ERROR", "tool_error")


def test_private_content_is_recorded_only_on_request(spans, monkeypatch):
    def private(found):
        return "novak" in str([dict(span.attributes) for span in found]).lower()

    monkeypatch.delenv("ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE", raising=False)
    assert not private(spans(LOOKUP, OK))
    monkeypatch.setenv("ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE", "content")
    found = spans(LOOKUP, OK)
    assert json.loads(found[2].attributes["gen_ai.tool.call.result"])["last_name"] == "Novak"
    assert json.loads(found[2].attributes["gen_ai.tool.call.arguments"])["booking_code"] == "SB-1001"


def test_a_crash_is_visible_but_its_text_stays_out_of_the_trace(provider, monkeypatch):
    def crash(*args):
        raise RuntimeError("cannot read the answer for Novak")

    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(lab1, "work_on", crash)
    with pytest.raises(RuntimeError):
        answer_ticket(None, None, Ticket("T-1", "Q"))
    (root,) = exporter.get_finished_spans()
    assert (root.status.status_code.name, root.attributes["error.type"]) == ("ERROR", "RuntimeError")
    assert "Novak" not in root.to_json()  # also looks at the events and the status text


# --- The incidents (spoilers) ----------------------------------------------------------------------


@pytest.mark.parametrize("incident, changed", [("a", "hotel.bookings.copied_on"), ("b", "hotel.policies.version")])
def test_each_incident_leaves_exactly_one_clue_and_no_error(spans, incident, changed):
    def clues(found):
        assert "ERROR" not in [span.status.status_code.name for span in found]
        return {
            name: value
            for span in found
            for name, value in span.attributes.items()
            if name in ("hotel.bookings.copied_on", "hotel.policies.version")
        }

    good = clues(spans(*lab1_incident.WRONG_ANSWER))
    lab1_tools.SENT.clear()
    lab1_incident.BREAK[incident]()
    bad = clues(spans(*lab1_incident.WRONG_ANSWER))
    assert [name for name in good if good[name] != bad[name]] == [changed]


def test_the_broken_input_explains_the_wrong_answer():
    lab1_incident.old_bookings()
    booking = json.loads(lab1_tools.lookup_booking("SB-1001", "Novak"))
    assert (booking["arrival"], lab1_tools.COPIED_ON) == (lab1_tools.in_days(10), lab1_tools.in_days(-9))

    lab1_incident.old_policies()
    rule = lab1.DOCUMENTS[2]["source"]["content"][0]["text"]
    assert "until 18:00 hotel time on the arrival date" in rule


@pytest.fixture
def private_provider(monkeypatch):
    """A program may register only one provider, and the tests above have done it. So record_to() gets its own."""

    def register(provider):
        monkeypatch.setattr(lab1_trace, "tracer", provider.get_tracer("lab1"))
        # The SDK's clients ask OpenTelemetry for the registered provider when they are created.
        monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: provider.get_tracer("sdk"))

    monkeypatch.setattr(trace, "set_tracer_provider", register)


@pytest.mark.parametrize("incident", ["a", "b"])
def test_an_incident_run_from_start_to_end(incident, private_provider, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lab1_fake, "FakeAPI", lambda scripts, **slow: FakeAPI(scripts))  # no rate limit, no waiting
    good_version = lab1.documents_version()
    assert lab1_incident.main([incident]) == 0

    out = capsys.readouterr().out
    assert "Ticket T-4" in out and "You can cancel today for free." in out
    found = [json.loads(line) for line in (tmp_path / f"traces/incident-{incident}.jsonl").read_text().splitlines()]
    roots = [span for span in found if span["parent_id"] is None]
    assert len(roots) == 7
    (version,) = {root["attributes"]["hotel.policies.version"] for root in roots}
    assert (version == good_version) == (incident == "a")
    kept = (tmp_path / f"traces/policies-{version}.md").read_text(encoding="utf-8")
    assert (kept == lab1_incident.POLICIES) == (incident == "a")


# --- The trace file and the viewer -----------------------------------------------------------------


def record(file, *tickets):
    with lab1_trace.record_to(str(file)):
        for number, replies in enumerate(tickets, start=1):
            answer_ticket(FakeAPI({"Q": replies}).client, RateLimits(0.01), Ticket(f"T-{number}", "Q"))


def test_the_viewer_shows_every_ticket_and_every_step(private_provider, tmp_path, capsys):
    file = tmp_path / "new folder" / "t.jsonl"
    record(file, [LOOKUP, error(500, "api_error"), LOOKUP, OK], [OK])

    lab1_trace.main([str(file)])
    out = capsys.readouterr().out
    assert out.index("T-1  20") < out.index("T-2  20")  # the date of the run
    steps = re.findall(r"s ( +)(\w+)\S* ?\S*  \[(\w+)\]", out[: out.index("T-2  20")])
    assert [(len(indent), name, status) for indent, name, status in steps] == [
        (1, "invoke_agent", "UNSET"),
        (3, "anthropic", "OK"),
        (3, "execute_tool", "UNSET"),
        (3, "anthropic", "ERROR"),
        (3, "anthropic", "OK"),
        (3, "execute_tool", "UNSET"),
        (3, "anthropic", "OK"),
    ]
    assert "hotel.bookings.copied_on=" in out and "gen_ai.tool.call.id" not in out

    lab1_trace.main([str(file), "T-1", "--all"])
    out = capsys.readouterr().out
    assert "gen_ai.tool.call.id = toolu_" in out and "T-2" not in out


def test_the_viewer_mentions_tickets_that_never_finished(private_provider, tmp_path, capsys):
    file = tmp_path / "t.jsonl"
    record(file, [LOOKUP, OK])
    lines = file.read_text().splitlines()
    file.write_text("\n".join(line for line in lines if "invoke_agent" not in line))
    lab1_trace.main([str(file)])
    assert "3 span(s) belong to tickets that never finished" in capsys.readouterr().out


def test_a_second_run_replaces_the_file_and_no_path_writes_nothing(private_provider, tmp_path):
    file = tmp_path / "t.jsonl"
    record(file, [OK], [OK])
    record(file, [OK])
    assert len(file.read_text().splitlines()) == 2  # one ticket: its span and one API call
    file.unlink()
    with lab1_trace.record_to(None):
        answer_ticket(FakeAPI({"Q": [OK]}).client, RateLimits(), Ticket("T-1", "Q"))
    assert list(tmp_path.iterdir()) == []
