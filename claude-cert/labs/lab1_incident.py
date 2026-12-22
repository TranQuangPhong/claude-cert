"""Lab 1 part 2: two incidents to find in a trace.

    python lab1_incident.py a             # writes traces/incident-a.jsonl (fake API: no key, no cost)
    python lab1_incident.py b             # writes traces/incident-b.jsonl
    python lab1_incident.py a --live      # the real API: Claude itself reads the broken input (3 tickets, a few cents)

SPOILERS BELOW. Diagnose both traces first, then read on.

The complaint is the same both times, and so is the wrong answer. The origin is different.
"""

import argparse
import logging
import sys
from pathlib import Path

import anthropic

import lab1
import lab1_fake
import lab1_tools
import lab1_trace
from lab1 import Ticket
from lab1_fake import reply, text, tool_use
from lab1_queue import RateLimits

COMPLAINT = """COMPLAINT, received today at the front desk
  Guest Novak, booking SB-1001, arrival tomorrow:
  "Your assistant told me, also by email, that I can cancel today for free. So I cancelled, and you charged me $120!"
  The front desk checked: the charge is correct."""
























# (Empty lines, so that the answer is not on your screen by accident.)
























POLICIES = (Path(__file__).parent / "policies.md").read_text(encoding="utf-8")


def old_bookings() -> str:
    """Incident a: a bad tool result. The nightly copy job has failed for 9 days, and nobody noticed.

    Since then the guest moved the arrival from "in 10 days" to tomorrow. The tool returns the old date, and is_error
    is False: for the code this is a normal, successful lookup.
    """
    lab1_tools.COPIED_ON = lab1_tools.in_days(-9)
    lab1_tools.BOOKINGS["SB-1001"]["arrival"] = lab1_tools.in_days(10)
    return POLICIES


def old_policies() -> str:
    """Incident b: a stale document. The assistant was started with last year's policies, where the rule was softer.

    The citation is valid: it points at real text. The text is just not the rule any more.
    """
    today = """free cancellation until 18:00 hotel time on the calendar day two days before the arrival date (arrival
  10 June: until 18:00 on 8 June)"""
    last_year = """free cancellation until 18:00 hotel time on the arrival date (arrival
  10 June: until 18:00 on 10 June)"""
    if today not in POLICIES:
        raise ValueError("policies.md has changed: update the text in old_policies()")
    policies = POLICIES.replace(today, last_year)
    lab1.DOCUMENTS = lab1.load_documents(policies)
    return policies


BREAK = {"a": old_bookings, "b": old_policies}  # each returns the policies that the assistant runs with

# The fake API cannot read, so its wrong answer is written here by hand. With --live, Claude makes the mistake itself.
QUESTION = "My booking is SB-1001, last name Novak. What if I cancel today? Please email me the answer."
WRONG_ANSWER = [
    reply(tool_use("lookup_booking", booking_code="SB-1001", last_name="Novak"), stop="tool_use"),
    reply(
        tool_use(
            "send_email",
            kind="answer",
            to="novak@example.com",
            subject="SB-1001",
            body="You can cancel today for free.",
        ),
        stop="tool_use",
    ),
    reply(text("You can cancel today for free.", (2, 0)), text(" I have emailed you this answer.")),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run an incident and record its trace.")
    parser.add_argument("incident", choices=BREAK)
    parser.add_argument("--live", action="store_true", help="use the real API")
    args = parser.parse_args(argv)

    if args.live:
        client, limits = anthropic.Anthropic(max_retries=0, timeout=180), RateLimits()
        if not (client.api_key or client.auth_token or client.credentials):
            print("No credentials found. Set ANTHROPIC_API_KEY in this terminal first.", file=sys.stderr)
            return 2
        questions = [lab1.LIVE_TICKETS[0], QUESTION, lab1.LIVE_TICKETS[2]]
    else:
        scripts = lab1_fake.DEMO | {QUESTION: WRONG_ANSWER}  # the other tickets are as always
        api = lab1_fake.FakeAPI(scripts, limit=6, refill_seconds=6, latency=0.3)
        client, limits, questions = api.client, RateLimits(api.refill_seconds), list(scripts)

    policies = BREAK[args.incident]()
    tickets = [
        Ticket(f"T-{number}", question, guest=not question.startswith("Background:"))
        for number, question in enumerate(questions, start=1)
    ]
    file = f"traces/incident-{args.incident}.jsonl"
    with lab1_trace.record_to(file):
        answers = list(lab1.answer_all(client, limits, tickets))
    # Even in content mode the SDK records a document only as {"type": "anthropic_document"}, without its text. So the
    # service keeps the text itself, outside the trace, under the version that the trace names.
    kept = f"traces/policies-{lab1.documents_version()}.md"
    Path(kept).write_text(policies, encoding="utf-8", newline="\n")

    ticket = tickets[questions.index(QUESTION)]
    print(f"{COMPLAINT}\n\nTicket {ticket.id}, answer of the assistant:\n  {answers[tickets.index(ticket)].text}")
    print(f"\nThe trace of all {len(tickets)} tickets:  python lab1_trace.py {file}")
    print(f"The policies that the assistant ran with:  {kept}")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # a piped Windows console is not UTF-8
    logging.getLogger("lab1").addHandler(logging.NullHandler())  # no log lines: the trace is the evidence here
    logging.getLogger("lab1").propagate = False
    sys.exit(main())
