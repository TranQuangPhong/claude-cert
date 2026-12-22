"""Lab 1, part 3 of 3: the two tools, on fake in-memory data.

Claude never runs a tool. It only asks ("call lookup_booking with this code"), and run_tool() below does the work.
"""

import json
import logging
import threading
from datetime import date, timedelta

from opentelemetry import trace

log = logging.getLogger("lab1")

# --- What Claude sees: names, descriptions and input schemas ---------------------------------------

# strict: true makes the API guarantee that the input matches the schema (right names, right types).
# It does not guarantee that the values make sense, so the functions below still check them.
TOOLS = [
    {
        "name": "lookup_booking",
        "description": (
            "Read one hotel booking: rate type, rooms, dates, price and the guest's email. It also returns today's "
            "date at the hotel. Use it when the answer depends on the guest's own booking. It needs the booking code "
            "and the last name on the booking; if the guest did not give both, ask for them instead of guessing."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "booking_code": {"type": "string", "description": "Looks like SB-1001"},
                "last_name": {"type": "string", "description": "Last name on the booking"},
            },
            "required": ["booking_code", "last_name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_email",
        "description": (
            "Send one email to the guest. It cannot be undone. Use it only when the guest asks for an email. "
            "Each ticket can send one email of each kind; a second call of the same kind sends nothing."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["answer", "booking_summary"]},
                "to": {"type": "string", "description": "Email address"},
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "Plain text"},
            },
            "required": ["kind", "to", "subject", "body"],
            "additionalProperties": False,
        },
    },
]


# --- lookup_booking: reads only, so calling it twice is harmless -----------------------------------


def in_days(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


# Our own copy of the hotel's booking system. A nightly job makes a new copy, so reading it is fast and costs nothing.
COPIED_ON = in_days(0)

# Each booking meets a different rule in policies.md, section 3.
BOOKINGS = {
    "SB-1001": {  # flexible, but inside the last two days: the first night is charged
        "last_name": "Novak", "email": "novak@example.com", "rate": "flexible", "rooms": 1, "room": "standard",
        "arrival": in_days(1), "nights": 3, "price_per_night_usd": 120,
    },
    "SB-1002": {  # saver: no refund, but the dates can move once for $25
        "last_name": "Garcia", "email": "garcia@example.com", "rate": "saver", "rooms": 1, "room": "family",
        "arrival": in_days(20), "nights": 2, "price_per_night_usd": 153,
    },
    "SB-1003": {  # group: section 3 does not apply at all
        "last_name": "Lee", "email": "lee@example.com", "rate": "group", "rooms": 6, "room": "standard",
        "arrival": in_days(30), "nights": 2, "price_per_night_usd": 110,
    },
}  # fmt: skip


def lookup_booking(booking_code: str, last_name: str) -> str:
    trace.get_current_span().set_attribute("hotel.bookings.copied_on", COPIED_ON)
    code = booking_code.strip().upper()
    booking = BOOKINGS.get(code)
    # One message for "no such code" and for "wrong name". Two messages would tell a stranger which codes exist.
    if booking is None or booking["last_name"].casefold() != last_name.strip().casefold():
        return "No booking found for this code and last name."  # a normal answer, not a tool failure
    return json.dumps({"booking_code": code, "today_at_hotel": date.today().isoformat(), **booking})


# --- send_email: changes the outside world, so a repeated call must not send twice -----------------

# Lab 1 leaves one hole open on purpose: `to` can be any address. Together with private data (lookup_booking) and
# untrusted text (the ticket), a guest could trick Claude into mailing data out. Lab 2 attacks this, then closes it.

SENT: dict[str, dict] = {}  # key -> email; the stand-in for a table with a unique index
SENT_LOCK = threading.Lock()  # several workers share SENT (in Go: a sync.Mutex next to the map)


def send_email(ticket_id: str, kind: str, to: str, subject: str, body: str) -> str:
    if "@" not in to:
        raise ValueError(f"Not sent: {to!r} is not an email address. Ask the guest for the address.")
    # The key comes from business facts: this ticket, this kind of email. tool_use.id would not work, because Claude
    # gives a new id each time it asks. ticket_id comes from our code, so Claude cannot change it.
    key = f"{ticket_id}:{kind}"
    with SENT_LOCK:  # like INSERT ... ON CONFLICT DO NOTHING: only the first caller gets the key
        if key in SENT:
            return f"Already sent to {SENT[key]['to']} for this ticket. Nothing was sent again."
        SENT[key] = {"to": to, "subject": subject, "body": body}
    log.info("[%s] send_email (stub, only this log line): to=%s subject=%r", ticket_id, to, subject)
    return f"Sent to {to}."


# --- The dispatcher --------------------------------------------------------------------------------


def run_tool(ticket_id: str, name: str, args: dict) -> tuple[str, bool]:
    """Return (text for Claude, is_error). A broken tool does not crash the ticket: Claude reads the error."""
    try:
        if name == "lookup_booking":
            return lookup_booking(**args), False  # **args: {"last_name": "Lee"} becomes last_name="Lee"
        if name == "send_email":
            return send_email(ticket_id, **args), False
        return f"There is no tool named {name}.", True
    except ValueError as err:  # our own message, written for Claude
        return str(err), True
    except Exception:  # anything unexpected: the details go to our log, not to Claude
        log.exception("[%s] %s failed", ticket_id, name)
        return f"{name} failed and its result is unknown. Do not guess the result and do not call it again.", True
