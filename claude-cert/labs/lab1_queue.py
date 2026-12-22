"""Lab 1, part 2 of 3: the rate-limit-aware queue.

Two objects, and all workers share them:

    TicketQueue   which ticket is next? Guests go before background jobs. A full queue says no at once (backpressure).
    RateLimits    may this API call go now? One 429 slows down every worker, not only the one that got it.

The retry sits around ONE API call, never around a whole ticket. Starting a ticket again from the top would pay again
for every call before the failed one, and repeat its side effects. (send_email also protects itself against a second
send, see lab1_tools.py. Two guards are better than one.)

Facts checked on 2026-12-13 at platform.claude.com/docs: api/rate-limits, api/errors.
"""

import logging
import queue
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import Future
from typing import Callable

import anthropic
import httpx2

import lab0

log = logging.getLogger("lab1")

MAX_ATTEMPTS = 4  # per API call
RESERVE = 0.2  # a background job starts only while more than 20% of every limit is left; the rest is for guests


class RateLimits:
    """What we know about the API's limits, per model, because every model has its own limits.

    The limits belong to the organization, so a 429 for one worker is news for all of them.
    """

    def __init__(self, refill_seconds: float = 60):
        self.refill_seconds = refill_seconds  # an empty limit is full again after this time (the fake API is faster)
        self.lock = threading.Lock()
        # defaultdict(float): a map that gives 0.0 for a missing key, like a Go map[string]float64
        self.paused_until: dict[str, float] = defaultdict(float)  # after a 429: nobody sends before this time
        self.next_slot: dict[str, float] = defaultdict(float)  # the first moment that nobody has booked yet
        self.gap: dict[str, float] = defaultdict(float)  # seconds between two slots; 0 = full speed
        self.background_at: dict[str, float] = defaultdict(float)  # no new background job before this time

    def call(self, model: str, send: Callable):
        """Send one API call, with the only retry loop of this lab (the SDK's own retries are off, see lab1.py)."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.wait_for_turn(model)
            try:
                response = send()
            except (anthropic.APIError, httpx2.TransportError) as err:
                # Lab 0 already knows which errors are worth a retry, and that a spend-cap 429 is not.
                retry = lab0.should_retry(err, answer_started=False)
                wait = lab0.wait_seconds(err, attempt)  # retry-after if the server sent it, else backoff with jitter
                rate_limited = retry and isinstance(err, anthropic.RateLimitError)
                if rate_limited:
                    self.slow_down(model, wait)  # tell the others, also when we give up ourselves
                if attempt == MAX_ATTEMPTS or not retry:
                    raise
                log.info("attempt %d failed: %s; wait %.1f s", attempt, lab0.describe(err), wait)
                if not rate_limited:
                    time.sleep(wait)  # a 5xx or a lost connection: only this call waits
                continue
            self.learn(model, response.headers)
            return response.parse()
        raise AssertionError("unreachable")

    def wait_for_turn(self, model: str) -> None:
        """Book the next free slot, then sleep until it comes (the idea of Reserve() in Go's x/time/rate).

        First come, first served. If everybody woke up and raced for one slot, an unlucky call could lose every race
        and use up its attempts while newer calls pass it.
        """
        while True:
            with self.lock:
                now = time.monotonic()
                slot = max(now, self.next_slot[model], self.paused_until[model])
                self.next_slot[model] = slot + self.gap[model]
            time.sleep(slot - now)
            if time.monotonic() >= self.paused_until[model]:
                return
            # A new 429 came while we slept, and our slot is inside its pause: book again.

    def slow_down(self, model: str, wait: float) -> None:
        """After a 429: everybody stops for `wait` seconds, then goes one at a time. Without the gap all workers
        would start again together and hit the limit again."""
        with self.lock:
            self.paused_until[model] = max(self.paused_until[model], time.monotonic() + wait)
            self.gap[model] = 1.0

    def learn(self, model: str, headers) -> None:
        """After a success: speed up again, and read in the headers how much is left."""
        left = {}
        for kind in ("requests", "input-tokens", "output-tokens"):
            try:
                name = f"anthropic-ratelimit-{kind}"
                left[kind] = int(headers[f"{name}-remaining"]) / int(headers[f"{name}-limit"])
            except (KeyError, ValueError, ZeroDivisionError):
                pass  # header missing or strange: we know nothing about this limit
        with self.lock:
            self.gap[model] = self.gap[model] / 2 if self.gap[model] > 0.1 else 0.0  # twice as fast each time
            if not left:
                return
            # The limit that runs out first is the one that counts. It refills all the time (a token bucket), so we
            # wait only until the reserve is back, not until the -reset header, which is when it is completely full.
            tightest = min(left, key=left.get)
            hold = max(0.0, RESERVE - left[tightest]) * self.refill_seconds
            self.background_at[model] = time.monotonic() + hold
        if hold:
            log.info("%s: %.0f%% left; background jobs wait %.1f s", tightest, left[tightest] * 100, hold)

    def background_wait(self, model: str) -> float:
        """Seconds until a background job may start. 0 or less means now."""
        with self.lock:
            free_at = max(self.paused_until[model], self.next_slot[model], self.background_at[model])
            return free_at - time.monotonic()


class TicketQueue:
    """Two waiting lines and a few worker threads. In Go: goroutines that read from two channels, guests first."""

    def __init__(self, handle: Callable, limits: RateLimits, model: str, workers: int = 3, max_waiting: int = 10):
        self.handle, self.limits, self.model, self.max_waiting = handle, limits, model, max_waiting
        self.guests: deque = deque()
        self.background: deque = deque()
        self.changed = threading.Condition()  # a lock plus "wake up, something changed" (Go: sync.Cond)
        self.closing = False
        for number in range(1, workers + 1):
            # daemon: these threads do not keep the program alive after Ctrl+C
            threading.Thread(target=self._work, name=f"worker-{number}", daemon=True).start()

    def submit(self, ticket) -> Future:
        """Return a Future: a box that will hold the answer (in Go: a channel that gets one value).

        Raise queue.Full when the line is too long. An honest "we are busy" now is better than an answer in an hour.
        Each line has its own maximum, so background jobs can never fill up the guests' line.
        """
        line = self.guests if ticket.guest else self.background
        with self.changed:
            if len(line) >= self.max_waiting:
                raise queue.Full
            future: Future = Future()
            line.append((ticket, future))
            self.changed.notify()
            return future

    def close(self) -> None:
        """No more tickets will come: the workers finish what is waiting, then stop."""
        with self.changed:
            self.closing = True
            self.changed.notify_all()

    def _work(self) -> None:
        while job := self._next():  # take a job; stop when there is none
            ticket, future = job
            try:
                future.set_result(self.handle(ticket))
            except Exception as err:  # a bug in one ticket must not kill the worker
                future.set_exception(err)

    def _next(self):
        """Wait for the next job. A background job starts only when no guest waits and the limits have room.

        The check is here, before a worker takes the job. Later would be too late: background jobs that wait for the
        limit would hold all workers, and a new guest would wait behind them.
        """
        with self.changed:
            while True:
                if self.guests:
                    return self.guests.popleft()
                wait = self.limits.background_wait(self.model) if self.background else None
                if self.background and wait <= 0:
                    return self.background.popleft()
                if self.closing and not self.background:
                    return None
                self.changed.wait(timeout=wait)  # sleep until submit() or close() wakes us, or the time is over
