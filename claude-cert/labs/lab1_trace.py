"""Lab 1 part 2: tracing. What is recorded, where it goes, and a small viewer.

    python lab1.py --fake --trace traces/good.jsonl     # write a trace, one JSON line per span
    python lab1_trace.py traces/good.jsonl              # show it as a tree, one block per ticket
    python lab1_trace.py traces/good.jsonl T-4          # one ticket
    python lab1_trace.py traces/good.jsonl T-4 --all    # ...with every attribute

Who makes which span:

    invoke_agent support_assistant     our code, answer_ticket() in lab1.py: one per ticket, the parent of the rest
      anthropic.messages.create        the SDK, by itself: one per API call, so one for every 429 too
      execute_tool lookup_booking      our code, traced_tool() in lab1.py: the SDK cannot see a tool that we run

A trace is all spans with the same trace_id. Go's context.Context carries the parent from call to call; Python does it
with a hidden variable per thread, so a span started inside another one becomes its child.

Facts checked on 2026-12-20 at platform.claude.com/docs (manage-claude/opentelemetry/sdk, api/opentelemetry/spans) and
by running SDK 2.20.0.
"""

import argparse
import json
import sys
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.trace import Status, StatusCode

# Without a TracerProvider this tracer makes empty spans that cost almost nothing. So the code in lab1.py always
# creates its spans, and record_to() alone decides whether anybody keeps them.
tracer = trace.get_tracer("lab1")


@contextmanager
def span(name: str, attributes: dict):
    """A span around a block of our code. If the block crashes, the span keeps the type of the error, not its text.

    OpenTelemetry's default also records the message and the stack trace, and a message can hold private data:
    "cannot read the answer for novak@example.com". The full error belongs in the log.
    """
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except Exception as err:
            current.set_status(Status(StatusCode.ERROR))
            current.set_attribute("error.type", type(err).__name__)
            raise


@contextmanager
def record_to(path: str | None):
    """Write every span that ends inside this block to a file. No path: record nothing. Once per program."""
    if not path:
        yield
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        provider = TracerProvider(resource=Resource.create({"service.name": "hotel-support-assistant"}))
        # The console exporter, but into a file and with one line per span. In production only this line changes:
        # an OTLP exporter sends the same spans to a collector.
        exporter = ConsoleSpanExporter(out=file, formatter=lambda span: span.to_json(indent=None) + "\n")
        # Batch: a background thread writes, so a slow exporter never slows down a ticket.
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        try:
            yield
        finally:
            provider.shutdown()  # write what is still waiting; without this the last spans are lost


# --- The viewer ------------------------------------------------------------------------------------

# What the tree shows. Everything else is in the file, or use --all.
SHOWN = {
    "gen_ai.request.model": "model",
    "gen_ai.request.max_tokens": "max_tokens",
    "anthropic.message.stop_reason": "stop_reason",
    "gen_ai.usage.input_tokens": "input",  # on a span this already includes the cached tokens
    "gen_ai.usage.cache_read.input_tokens": "cache_read",
    "gen_ai.usage.output_tokens": "output",
    "error.type": "error",
}


def seconds(span: dict, key: str) -> float:
    return datetime.fromisoformat(span[key]).timestamp()


def show(span: dict, children: dict, start: float, depth: int, everything: bool) -> None:
    took = seconds(span, "end_time") - seconds(span, "start_time")
    status = span["status"]["status_code"]
    print(f"{seconds(span, 'start_time') - start:+6.2f}s {took:5.2f}s  {'  ' * depth}{span['name']}  [{status}]")
    values = {
        SHOWN.get(name, name): value
        for name, value in span["attributes"].items()
        if everything or name in SHOWN or name.startswith("hotel.")  # hotel.*: our own attributes
    }
    indent = " " * (18 + 2 * depth)
    if everything:
        for name, value in values.items():
            words = str(value)
            print(f"{indent}{name} = {words[:500]}{'... (cut, the rest is in the file)' if len(words) > 500 else ''}")
    elif values:
        print(indent + "  ".join(f"{name}={value}" for name, value in values.items()))
    for child in sorted(children[span["context"]["span_id"]], key=lambda s: s["start_time"]):
        show(child, children, start, depth + 1, everything)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show a trace file as a tree.")
    parser.add_argument("file")
    parser.add_argument("ticket", nargs="?", help="only this ticket, like T-4")
    parser.add_argument("--all", action="store_true", help="every attribute, not only the important ones")
    args = parser.parse_args(argv)

    spans = [json.loads(line) for line in Path(args.file).read_text(encoding="utf-8").splitlines()]
    children = defaultdict(list)  # parent span_id -> its spans; the tickets themselves have no parent
    for span in spans:
        children[span["parent_id"]].append(span)
    print(" start  took   span  [status]     (start: seconds after the ticket was taken from the queue)")
    for root in sorted(children[None], key=lambda s: s["start_time"]):
        ticket = root["attributes"].get("gen_ai.conversation.id")
        if args.ticket in (None, ticket):
            started = datetime.fromtimestamp(seconds(root, "start_time"))  # local time; the file has UTC
            print(f"\n{ticket}  {started:%Y-%m-%d %H:%M:%S}  trace_id {root['context']['trace_id']}")
            show(root, children, seconds(root, "start_time"), 0, args.all)
    # A span is written when it ends. After Ctrl+C a ticket's own span is missing, but its finished children are here.
    known = {span["context"]["span_id"] for span in spans}
    lost = [span for span in spans if span["parent_id"] and span["parent_id"] not in known]
    if lost:
        print(f"\n{len(lost)} span(s) belong to tickets that never finished. They are only in the file.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # a piped Windows console is not UTF-8
    sys.exit(main())
