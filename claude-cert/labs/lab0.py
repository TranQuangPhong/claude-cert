"""Lab 0: a streamed call, retries by error class, a cached system prompt, and the cost of each call.

    ./.venv/Scripts/Activate.ps1                    # once per terminal
    python lab0.py                                  # two built-in questions, so call 2 can read the cache
    python lab0.py "Can I bring my dog?" "Is parking free?"
    python lab0.py --model claude-haiku-5-5

Each question is a separate call with the same system prompt. Nothing is remembered between questions.
Facts checked on 2026-12-12 at platform.claude.com/docs: pricing, prompt-caching, api/errors, api/handle-errors.
"""

import argparse
import random
import sys
import time
from pathlib import Path
from typing import NamedTuple

import anthropic
# The SDK's HTTP library. The docs say a connection that drops mid-stream raises its TransportError;
# SDK 2.20.0 wraps the drop in APIConnectionError instead, so we catch both.
import httpx2

# HOW TO READ THIS FILE: start at main(), at the bottom. It calls the functions above it like this:
#
#   main()                for each question:
#     ask()                 send it and print the answer while it streams in
#       should_retry()        the call failed: is it worth sending again?
#       wait_seconds()        if yes, how long to wait first
#     report()              print the token usage and the cost (the math is in cost())
#
# Python syntax you meet on the way, with the closest Go:
#
#   with X as s:              s := X, then s.Close() runs by itself when the block ends
#   try: ... except E as err: if err != nil, but only for errors of type E
#   raise                     return the error to the caller
#   isinstance(err, (A, B))   is err of type A or B? (like errors.As)
#   a or b                    a, or b when a is empty, zero or None (None is nil)
#   f"cost {x}"               fmt.Sprintf("cost %v", x)

MAX_ATTEMPTS = 4
MAX_TOKENS = 4096  # thinking + answer; low on purpose, as a cost cap

INSTRUCTIONS = """You are the support assistant of Sunrise Bay Hotel.
Answer only from the policies below, in at most 4 sentences, and name the section you used.
If the policies do not cover the question, say so and point the guest to the front desk.

"""


class Price(NamedTuple):
    """US dollars per million tokens, default global routing (a workspace set to US-only pays 1.1x)."""

    input: float
    cache_write: float  # 5-minute TTL
    cache_read: float
    output: float


PRICES = {
    "claude-opus-5-5": Price(4.00, 5.00, 0.20, 20.00),
    "claude-sonnet-5-5": Price(2.00, 2.50, 0.10, 10.00),
    "claude-haiku-5-5": Price(0.10, 0.125, 0.01, 0.50),  # prompts up to 100K tokens
}


# --- 1. Cached system prompt ---------------------------------------------------------------------


def build_system() -> list[dict]:
    """The cache matches an identical prefix (tools -> system -> messages), up to the cache_control mark.

    So nothing that changes per call may go in here: no date, no user name, no request id.
    The question comes after the mark, in `messages`, and can differ every time.
    """
    policies = (Path(__file__).parent / "policies.md").read_text(encoding="utf-8")  # file next to this one
    # cache_control means "cache everything up to here" (for 5 minutes, and each read restarts the clock).
    return [{"type": "text", "text": INSTRUCTIONS + policies, "cache_control": {"type": "ephemeral"}}]


# --- 2. Retries by error class -------------------------------------------------------------------

# After a stream starts, the HTTP status is already 200. An error then arrives as an event inside the
# stream, so only its error.type says what happened.
RETRYABLE_IN_STREAM = {"overloaded_error", "api_error", "timeout_error", "rate_limit_error"}

# Also a 429 rate_limit_error, but waiting a few seconds never helps. Only error_code tells them apart.
SPEND_LIMIT_CODES = {"enforced_spend_limit_reached", "contract_spend_limit_reached"}


def should_retry(err: Exception, answer_started: bool) -> bool:
    """Ask "can the same request succeed in a few seconds?". Narrow cases come before broad ones."""
    if answer_started:
        return False  # half an answer is on screen; a new call would print a second, different one
    if isinstance(err, (anthropic.APIConnectionError, httpx2.TransportError)):
        return True  # no response, a timeout, or a connection that dropped
    if isinstance(err, anthropic.APIStatusError):  # the server did answer, with an error
        # a) Monthly spend limit reached: waiting does not help.
        if err.error_code in SPEND_LIMIT_CODES:
            return False
        # b) The error came inside the stream: the status is useless (200), so look at the type.
        if err.status_code == 200:
            return err.type in RETRYABLE_IN_STREAM
        # c) The server gives its own advice in a header: follow it.
        server_says = err.response.headers.get("x-should-retry")
        if server_says in ("true", "false"):
            return server_says == "true"
        # d) Otherwise decide by status: True for the temporary ones listed here, False for the rest.
        return isinstance(
            err,
            (
                anthropic.RateLimitError,  # 429
                anthropic.InternalServerError,  # every 5xx, including 529 overloaded
                anthropic.RequestTimeoutError,  # 408
                anthropic.ConflictError,  # 409
            ),
        )
    return False  # 400, 401, 403, 404, 413...: the request itself is wrong, so it fails again


def wait_seconds(err: Exception, attempt: int) -> float:
    """Wait as long as the server asks, else back off: up to 0.5 s, 1 s, 2 s... with random jitter."""
    if isinstance(err, anthropic.APIStatusError):
        try:  # 1st choice: the server's own number, from the retry-after header
            seconds = float(err.response.headers["retry-after"])
            if seconds > 0:
                return seconds
        except (KeyError, ValueError):  # no such header, or not a number
            pass  # do nothing here and go on to the line below
    # 2nd choice: a random wait whose upper limit doubles each time. Random, so that many clients
    # that failed together do not all come back at the same moment.
    return random.uniform(0, min(8.0, 0.5 * 2 ** (attempt - 1)))


# --- 3. The streamed call ------------------------------------------------------------------------


def ask(client: anthropic.Anthropic, model: str, system: list[dict], question: str) -> anthropic.types.Message:
    """Print the answer while it arrives and return the final message, which holds the usage."""
    for attempt in range(1, MAX_ATTEMPTS + 1):  # 1, 2, 3, 4
        answer_started = finished = False  # both start as False on every attempt
        try:
            # Send the request. The answer comes back as many small events, not as one big response.
            with client.messages.stream(
                model=model,
                max_tokens=MAX_TOKENS,
                output_config={"effort": "low"},  # short answers from a given text need little thinking
                system=system,  # the same text on every call: this part is cached
                messages=[{"role": "user", "content": question}],  # the part that changes
            ) as stream:
                for event in stream:  # each round waits for the next event from the server
                    if event.type == "text":  # a few more words of the answer
                        answer_started = True
                        print(event.text, end="", flush=True)  # show them now, without a line break
                    elif event.type == "message_stop":  # the server says: the answer is complete
                        finished = True
                if not finished:  # the server can close the stream early without any error
                    raise httpx2.RemoteProtocolError("the stream ended before message_stop")
                print()
                return stream.get_final_message()  # success: this also ends the retry loop
        # Any API or network error in the `try` part above jumps to here.
        except (anthropic.APIError, httpx2.TransportError) as err:
            # Give up: pass the same error on to main(), which prints it and stops.
            if attempt == MAX_ATTEMPTS or not should_retry(err, answer_started):
                raise
            # Try again: wait, then the `for` loop sends the same request once more.
            wait = wait_seconds(err, attempt)
            print(f"[attempt {attempt} failed: {describe(err)}; retry in {wait:.1f} s]", file=sys.stderr)
            time.sleep(wait)
    raise AssertionError("unreachable")


def describe(err: Exception) -> str:
    if isinstance(err, anthropic.APIStatusError):
        return f"{type(err).__name__} {err.status_code} {err.type}"
    return type(err).__name__


# --- 4. Usage and cost ---------------------------------------------------------------------------


def cost(usage: anthropic.types.Usage, price: Price) -> tuple[float, float]:
    """Return (what this call cost, what it would cost without the cache) in US dollars.

    `input_tokens` is only the part after the cache mark, not the whole prompt.
    """
    # The API reports 4 separate token counts, and each kind has its own price.
    written = usage.cache_creation_input_tokens or 0  # first call: stored in the cache (1.25x the input price)
    read = usage.cache_read_input_tokens or 0  # later calls: taken from the cache (0.05x to 0.1x)
    output = usage.output_tokens * price.output
    real = usage.input_tokens * price.input + written * price.cache_write + read * price.cache_read + output
    uncached = (usage.input_tokens + written + read) * price.input + output
    return real / 1_000_000, uncached / 1_000_000  # two results; prices are per million tokens


def report(number: int, model: str, message: anthropic.types.Message) -> float:
    usage = message.usage
    written, read = usage.cache_creation_input_tokens or 0, usage.cache_read_input_tokens or 0
    real, uncached = cost(usage, PRICES[model])
    print(f"--- call {number} | {model} | stop_reason: {message.stop_reason}")
    if message.stop_reason == "max_tokens":
        print("    cut off at MAX_TOKENS: the answer is incomplete")
    elif message.stop_reason == "refusal":
        print("    refused: ignore any text above. With no text, some refusal categories cost nothing")
    print(
        f"    input_tokens {usage.input_tokens:,} | cache_creation_input_tokens {written:,} | "
        f"cache_read_input_tokens {read:,} | output_tokens {usage.output_tokens:,}"
    )
    print(f"    cost ${real:.6f} (without cache: ${uncached:.6f})")
    if written == read == 0:
        print("    nothing was cached: is the system prompt below the model's minimum (512 tokens here)?")
    print()
    return real


def main(argv: list[str] | None = None, client: anthropic.Anthropic | None = None) -> int:
    # Read the command line: the questions and --model.
    parser = argparse.ArgumentParser(description="Ask the hotel support assistant.")
    parser.add_argument("questions", nargs="*", help="one call per question")
    parser.add_argument("--model", choices=PRICES, default="claude-opus-5-5")
    args = parser.parse_args(argv)
    questions = args.questions or ["Can I cancel a saver booking?", "Can I bring my 8 kg dog, and what does it cost?"]

    # The SDK retries twice by default. It is off here because this lab makes the decision itself:
    # two retry layers would multiply (4 attempts x 3 = 12 requests). In real code, prefer the SDK's.
    client = client or anthropic.Anthropic(max_retries=0)
    if not (client.api_key or client.auth_token or client.credentials):
        print("No credentials found. Set ANTHROPIC_API_KEY in this terminal first.", file=sys.stderr)
        return 2
    system = build_system()  # built once, so every call sends exactly the same text and can use the cache

    # The main loop: one question = one API call. `number` counts 1, 2, 3...
    total = 0.0
    for number, question in enumerate(questions, start=1):
        print(f"> {question}")
        try:
            # ask() runs first and returns the message, then report() prints its usage and returns the cost.
            total += report(number, args.model, ask(client, args.model, system, question))
        except (anthropic.AnthropicError, httpx2.TransportError) as err:  # also a failed sign-in
            print(f"\n[stopped: {describe(err)}] {err}", file=sys.stderr)
            return 1
    print(f"total: ${total:.6f} for {len(questions)} call(s)")
    return 0


# The program starts here when you run `python lab0.py` (not when the tests import this file).
if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # a piped Windows console is not UTF-8
    sys.exit(main())
