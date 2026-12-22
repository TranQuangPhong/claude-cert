"""Lab 1, part 1 of 3: the support assistant. Answers with citations, two tools, and one branch per stop reason.

    ./.venv/Scripts/Activate.ps1          # once per terminal
    python lab1.py --fake                 # no key, no cost: a fake API that sends 429s, a refusal and cut-off answers
    python lab1.py                        # the real API: three built-in guest tickets
    python lab1.py "Can I bring my dog?"  # the real API: one ticket per question
    python lab1.py --fake --trace traces/good.jsonl   # also record a trace (part 2 of the plan, see lab1_trace.py)

Each ticket is its own conversation. Nothing is remembered between tickets.
Facts checked on 2026-12-13 at platform.claude.com/docs: citations, handling-stop-reasons, refusals-and-fallback,
context-editing, handle-tool-calls, pricing.
"""

import argparse
import hashlib
import json
import logging
import queue
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import anthropic
import httpx2
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

import lab0
import lab1_trace
from lab1_queue import RateLimits, TicketQueue
from lab1_tools import TOOLS, run_tool

# HOW TO READ THIS LAB: start at main(), at the bottom of this file.
#
#   main()                     make the tickets, print the answers
#     answer_all()             put the tickets in the queue and wait for every answer
#     TicketQueue              [lab1_queue.py] a worker takes the next ticket and calls...
#     answer_ticket()          the span around one ticket
#       work_on()                one ticket from start to end: call Claude, then branch on stop_reason
#         call_claude()            one API call
#           RateLimits.call()        [lab1_queue.py] wait for our turn, send, retry a 429 or a 5xx
#         traced_tool()            the span around one tool
#           run_tool()               [lab1_tools.py] what Claude asked for
#         with_sources()           turn the citations into [1] [2] and a source list
#
# Python syntax you have not met in Lab 0, with the closest Go:
#
#   @dataclass                a struct
#   match x: case "a": ...    switch x { case "a": ... }, also without fallthrough
#   lambda: f(x)              func() { return f(x) }
#   **extra                   pass a map as named arguments
#   [*a, b]                   append(a, b): a new slice with everything from a, then b
#   if x := f(): ...          if x := f(); x != 0 { ... }   ("while x := f()" works the same way)
#   xs[-1]                    xs[len(xs)-1]
#   d1 | d2                   a new map with both; d2 wins when a key is in both
#   [f(x) for x in items]     a loop that appends f(x) to a new slice

log = logging.getLogger("lab1")

MODEL = "claude-opus-5-5"
# Only for refusals. Another model has its own safety classifiers, so it can often answer what the first one refused.
FALLBACK_MODEL = "claude-opus-4-8"
PRICES = lab0.PRICES | {FALLBACK_MODEL: lab0.Price(5.00, 6.25, 0.50, 25.00)}

MAX_TOKENS = 2_000  # thinking + answer
MAX_TOKENS_RETRY = 8_000
MAX_CALLS = 8  # per ticket; stops a conversation that asks for tools forever

SYSTEM = """You are the support assistant of Sunrise Bay Hotel. You answer one guest ticket.
Answer only from the policy documents and the tool results, in at most 5 sentences.
Before you use a rule, check that it applies to this kind of booking: some rules exclude others.
If the documents do not answer the question, say so and point the guest to the front desk. Never guess."""

HANDOFF = "I can't answer this one myself. I have passed it to our front desk, and a colleague will reply to you."
BUSY = "We are very busy right now. Please try again in a few minutes, or call the front desk."


@dataclass
class Ticket:
    id: str
    text: str
    guest: bool = True  # False: a background job, which can wait


@dataclass
class Answer:
    text: str
    sources: list[str] = field(default_factory=list)  # empty list by default, a new one for each Answer
    handoff: str = ""  # why a person must take over; "" means Claude answered
    emailed: bool = False  # the front desk must know this when it takes over
    calls: int = 0
    cost: float = 0.0


# --- 1. Documents and citations --------------------------------------------------------------------


def load_documents(policies: str) -> list[dict]:
    """policies.md as 10 documents (one per section), each with one text block per bullet.

    A block is the smallest thing Claude can cite, so here a citation points at exactly one rule. In "text" documents
    the API cuts the blocks itself, by sentence. No vector database: the whole file is only a few thousand tokens.
    """
    intro, *sections = re.split(r"^## ", policies, flags=re.MULTILINE)  # first part, then all the others
    documents = []
    for section in sections:
        title, body = section.split("\n", 1)
        # split() + join() glues wrapped lines together. Cutting at line ends would break the group rule in half:
        # "the rules in section 3 do" / "not apply to them".
        rules = [" ".join(rule.split()) for rule in re.split(r"^- ", body, flags=re.MULTILINE) if rule.strip()]
        documents.append(
            {
                "type": "document",
                "title": title,
                "context": " ".join(intro.split()),  # Claude reads it but cannot cite it
                "source": {"type": "content", "content": [{"type": "text", "text": rule} for rule in rules]},
                "citations": {"enabled": True},  # on every document or on none
            }
        )
    # Cache everything up to here: tools + system + documents. The guest's question comes after the mark.
    documents[-1]["cache_control"] = {"type": "ephemeral"}
    return documents


DOCUMENTS = load_documents((Path(__file__).parent / "policies.md").read_text(encoding="utf-8"))


def documents_version() -> str:
    """A short fingerprint of the rules that Claude really gets. One changed letter gives another version."""
    return hashlib.sha256(json.dumps(DOCUMENTS).encode()).hexdigest()[:8]


def with_sources(message) -> tuple[str, list[str]]:
    """Put [1], [2]... behind each cited claim and return the list of cited rules.

    The API guarantees that a citation points at real text. It does not guarantee that the text answers the question.
    """
    text, sources = "", []
    for block in message.content:
        if block.type != "text":
            continue  # a thinking block
        marks = ""
        for citation in block.citations or []:
            document = DOCUMENTS[citation.document_index]
            for rule in document["source"]["content"][citation.start_block_index : citation.end_block_index]:
                source = f"{document['title']}: {rule['text']}"
                if source not in sources:
                    sources.append(source)
                mark = f" [{sources.index(source) + 1}]"
                if mark not in marks:  # one claim can cite the same rule twice
                    marks += mark
        words = block.text.rstrip()
        text += words + marks + block.text[len(words) :]  # the mark goes before the space at the end: "free [1] and"
    return text.strip(), sources


# --- 2. One ticket, one branch per stop reason -----------------------------------------------------


def call_claude(client: anthropic.Anthropic, limits: RateLimits, model: str, **request):
    """One API call. Not streamed: a ticket is answered in one piece, and the headers are easy to read."""
    return limits.call(
        model,
        # with_raw_response gives us the headers too. The beta endpoint is needed only for context_management below.
        lambda: client.beta.messages.with_raw_response.create(
            model=model,
            system=SYSTEM,
            tools=TOOLS,
            # Claude decides when to think. Opus 5.5 works like this anyway; Opus 4.8 thinks only with this option.
            thinking={"type": "adaptive"},
            output_config={"effort": "low"},
            **request,
        ),
    )


def clear_old_results(keep: int) -> dict:
    """Request options that make the server remove all tool results except the newest `keep`, before Claude reads them.

    Our own history stays as it is: if we edited it ourselves, the thinking blocks in it would no longer be valid.
    """
    edit = {
        "type": "clear_tool_uses_20250919",
        "trigger": {"type": "tool_uses", "value": keep},  # start when there are more tool calls than this
        "keep": {"type": "tool_uses", "value": keep},  # counts single calls, not rounds
    }
    return {"betas": ["context-management-2025-06-27"], "context_management": {"edits": [edit]}}


def answer_ticket(client: anthropic.Anthropic, limits: RateLimits, ticket: Ticket) -> Answer:
    """The span around one ticket. Every span that starts inside it, in our code or in the SDK, becomes its child.

    gen_ai.* names come from OpenTelemetry's conventions, so any tool knows them. hotel.* names are our own.
    The attributes are metadata only: no ticket text, no names, no email address.
    """
    with lab1_trace.span(
        "invoke_agent support_assistant",
        {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "support_assistant",
            "gen_ai.conversation.id": ticket.id,  # exported in every mode, so never personal data
            "hotel.policies.version": documents_version(),
        },
    ) as span:
        result = work_on(client, limits, ticket)
        span.set_attributes(
            {
                "hotel.outcome": "handed_off" if result.handoff else "answered",
                "hotel.email_sent": result.emailed,
                "hotel.sources": [source.split(":")[0] for source in result.sources],  # the sections, not the text
                "hotel.calls": result.calls,
                "hotel.cost_usd": round(result.cost, 6),
            }
        )
        if result.handoff:
            span.set_attribute("hotel.handoff.reason", result.handoff)
        return result


def traced_tool(client: anthropic.Anthropic, ticket: Ticket, block) -> tuple[str, bool]:
    """The span around one tool call."""
    with lab1_trace.span(
        f"execute_tool {block.name}",
        {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": block.name,
            "gen_ai.tool.call.id": block.id,
        },
    ) as span:
        text, is_error = run_tool(ticket.id, block.name, block.input)
        if is_error:
            span.set_status(Status(StatusCode.ERROR))
            span.set_attribute("error.type", "tool_error")
        # The content is private (names, email, prices). We follow the SDK's own switch, which is off by default:
        # ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE=content
        if client.open_telemetry["traces"]["content_mode"] == "content":
            span.set_attribute("gen_ai.tool.call.arguments", json.dumps(block.input))
            span.set_attribute("gen_ai.tool.call.result", text)
        return text, is_error


def work_on(client: anthropic.Anthropic, limits: RateLimits, ticket: Ticket) -> Answer:
    """Every stop reason is an HTTP 200, so no error handler and no retry loop ever sees them. This switch does."""
    messages = [{"role": "user", "content": [*DOCUMENTS, {"type": "text", "text": ticket.text}]}]
    model, max_tokens, extra = MODEL, MAX_TOKENS, {}
    tool_rounds = []  # how many results each round of tool calls gave
    result = Answer(HANDOFF)

    def hand_off(reason: str) -> Answer:
        log.info("[%s] handed to a person: %s", ticket.id, reason)
        result.handoff = reason
        return result

    while result.calls < MAX_CALLS:
        try:
            message = call_claude(client, limits, model, max_tokens=max_tokens, messages=messages, **extra)
        except (anthropic.AnthropicError, httpx2.TransportError) as err:  # RateLimits.call() gave up
            log.warning("[%s] %s", ticket.id, err)  # the full message: a 400 says here what is wrong with our request
            return hand_off(lab0.describe(err))
        result.calls += 1
        paid, _without_cache = lab0.cost(message.usage, PRICES[model])
        result.cost += paid  # a little too high after some refusals: not all of them are billed
        log.info("[%s] %s -> %s", ticket.id, model, message.stop_reason)

        match message.stop_reason:
            case "end_turn" | "stop_sequence":  # finished (we set no stop_sequences, so here always end_turn)
                text, sources = with_sources(message)
                if not text:
                    return hand_off("empty answer")
                result.text, result.sources = text, sources
                return result

            case "tool_use":  # Claude waits for us: run the tools, send the results, go on
                if result.calls == MAX_CALLS:  # Claude could not read the results any more, so run nothing
                    break  # leaves the while loop (in Go it would leave only the switch)
                results = []
                for block in message.content:
                    if block.type == "tool_use":
                        text, is_error = traced_tool(client, ticket, block)
                        log.info("[%s] tool %s%s", ticket.id, block.name, " FAILED" if is_error else "")
                        if block.name == "send_email" and not is_error:
                            result.emailed = True
                        results.append(
                            {"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": is_error}
                        )
                # Claude's turn goes back unchanged, thinking blocks too. Then ALL results in ONE user message.
                messages.append({"role": "assistant", "content": message.content})
                messages.append({"role": "user", "content": results})
                tool_rounds.append(len(results))
                if extra:  # clearing is already on: never clear results that Claude has not read yet
                    extra = clear_old_results(keep=len(results))

            case "max_tokens":  # cut off by OUR limit. The same request would be cut off again, so raise the limit
                if max_tokens == MAX_TOKENS_RETRY:
                    return hand_off("the answer is too long")  # never send half an answer as if it were complete
                max_tokens = MAX_TOKENS_RETRY
                # Nothing is added to messages: the cut-off part, perhaps half a tool call, is thrown away.

            case "model_context_window_exceeded":  # cut off by the MODEL's limit: input + output filled the window
                # More max_tokens cannot help, so make the input smaller. (An input that is too big on its own never
                # gets here: that is a 400 "prompt is too long", and the except above hands it to a person.)
                if extra or len(tool_rounds) < 2:  # tried already, or there are no old results to clear
                    return hand_off("the conversation is too long")
                extra = clear_old_results(keep=tool_rounds[-1])

            case "refusal":  # a safety classifier said no. The same model would say no again: ask another model
                category = message.stop_details.category if message.stop_details else None
                # A refusal is HTTP 200 and its span is OK. SDK 2.20.0 does not record the category, so we do.
                trace.get_current_span().set_attribute("hotel.refusal.category", str(category))
                if category == "reasoning_extraction":
                    return hand_off("refused: our prompt must change")  # the docs: no other model helps here
                if model == FALLBACK_MODEL:
                    return hand_off(f"both models refused ({category})")
                model = FALLBACK_MODEL  # and stay on it for the rest of this ticket
                # In production, `fallbacks: "default"` (beta) lets the server do this branch inside one call.

            case "pause_turn":  # server tools (like web search) reached their limit of 10 rounds: send it back to go on
                # We have no server tools, so this cannot happen here. It only makes the list complete.
                messages.append({"role": "assistant", "content": message.content})

            case other:  # the API may add new values
                return hand_off(f"unknown stop reason {other}")

    return hand_off(f"no answer after {MAX_CALLS} calls")


# --- 3. The command line ---------------------------------------------------------------------------

LIVE_TICKETS = [
    # A trap: "free until 18:00 two days before" is a real rule with a valid citation, and the wrong answer here.
    "Can we cancel our 6-room booking for free?",
    "My booking is SB-1001, last name Novak. What does it cost if I cancel today? Please email me the answer.",
    "Do you offer babysitting in the evening?",  # not in the policies: the right answer is "I don't know"
]


def report(ticket: Ticket, result: Answer) -> None:
    print(f"\n> [{ticket.id}] {ticket.text}\n{result.text}")
    for number, source in enumerate(result.sources, start=1):
        print(f"    [{number}] {source}")
    if result.handoff:
        print(f"    NEEDS A PERSON: {result.handoff}" + (" (an email was already sent)" if result.emailed else ""))
    elif not result.sources:
        print('    no policy cited: normal for "I don\'t know", suspicious for anything else')
    print(f"    {result.calls} call(s), ${result.cost:.4f}")


def answer_all(client, limits: RateLimits, tickets: list[Ticket], workers: int = 3):
    """Send the tickets through the queue. Give one Answer per ticket, in the same order, each as soon as it is there.

    A function with `yield` is a generator: the caller's for loop gets the values one by one (Go: a range over func).
    """
    ticket_queue = TicketQueue(lambda t: answer_ticket(client, limits, t), limits, MODEL, workers=workers)
    waiting = []
    for ticket in tickets:
        try:
            waiting.append((ticket, ticket_queue.submit(ticket)))
        except queue.Full:
            waiting.append((ticket, None))
    ticket_queue.close()

    for ticket, future in waiting:
        if future is None:
            yield Answer(BUSY, handoff="the queue was full")
            continue
        while not future.done():  # a plain future.result() would ignore Ctrl+C on Windows
            time.sleep(0.1)
        try:
            answer = future.result()
        except Exception:  # a bug in our code: the other tickets still get their answers
            log.exception("[%s] crashed", ticket.id)
            answer = Answer(HANDOFF, handoff="a bug in our code, see the log")
        yield answer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The hotel support assistant.")
    parser.add_argument("questions", nargs="*", help="one ticket per question")
    parser.add_argument("--fake", action="store_true", help="use the fake API and its own tickets")
    parser.add_argument("--workers", type=int, default=3, choices=range(1, 11), metavar="1-10")
    parser.add_argument("--trace", metavar="FILE", help="record a trace; show it with lab1_trace.py")
    args = parser.parse_args(argv)

    if args.fake:
        import lab1_fake  # only needed here

        api = lab1_fake.demo()
        client, limits, questions = api.client, RateLimits(api.refill_seconds), list(lab1_fake.DEMO)
    else:
        # max_retries=0: RateLimits.call() is the only retry layer. Two layers would multiply (4 x 3 = 12 requests).
        # timeout: per attempt. The SDK's default is 10 minutes. With 4 attempts even this can take 12 minutes, so a
        # real service also needs one deadline for the whole ticket (Go: context.WithTimeout).
        client, limits = anthropic.Anthropic(max_retries=0, timeout=180), RateLimits()
        if not (client.api_key or client.auth_token or client.credentials):
            print("No credentials found. Set ANTHROPIC_API_KEY in this terminal, or use --fake.", file=sys.stderr)
            return 2
        questions = args.questions or LIVE_TICKETS

    tickets = [
        # A shortcut for the demo. In a real system the source decides (guest chat or batch job), never the text.
        Ticket(f"T-{number}", text, guest=not text.startswith("Background:"))
        for number, text in enumerate(questions, start=1)
    ]
    total = 0.0
    with lab1_trace.record_to(args.trace):
        for ticket, result in zip(tickets, answer_all(client, limits, tickets, args.workers)):
            report(ticket, result)
            total += result.cost
    print(f"\ntotal: ${total:.4f} for {len(tickets)} ticket(s)" + (" (fake money)" if args.fake else ""))
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # a piped Windows console is not UTF-8
    logging.basicConfig(format="%(asctime)s %(threadName)-10s %(message)s", datefmt="%H:%M:%S")
    log.setLevel(logging.INFO)
    sys.exit(main())
