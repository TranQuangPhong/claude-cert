# Postmortem: guest told "cancel for free", then charged $120

Incident: a | Date: 2026-12-20 | Author: Claude, from the recorded traces | Status: draft
Blameless: name the step that failed, not a person. One page.

## Summary
The assistant told guest Novak (SB-1001), in the answer and by email, that cancelling today was free; the guest
cancelled and was charged $120. The answer was based on a copy of the booking data that was 9 days old and still had
the old arrival date.

## Impact
- One guest got a wrong answer (T-4), and the email cannot be taken back.
- 2 of the 7 tickets in the trace read the old copy: T-4 and T-7 (3 lookups). Counted by `lookup_booking` spans with
  `hotel.bookings.copied_on` before the day of the run. T-7 asked about rate types; no error is known there.
- The copy is from 2026-12-11, so any booking changed since then can be wrong. The trace file covers one run only: the
  real number needs the same count over all traces since that day.

## Evidence
Trace `traces/incident-a.jsonl`, ticket T-4, recorded with content capture on.

| Step in the trace | Input good? | Output good? | How I know |
|---|---|---|---|
| Policies sent to Claude | - | Yes | version `ec6b91ae`, same as the healthy run and as today's policies.md |
| API call 1: asks for the lookup | Yes | Yes | right tool, code and last name |
| `execute_tool lookup_booking` | Yes | **No** | arrival 2026-12-30, but the guest arrives 2026-12-21; `copied_on` = 2026-12-11 |
| API call 2: writes the email | **No** | Follows its input | for arrival on 30 Dec, cancelling is free until 28 Dec 18:00 |
| `execute_tool send_email` | **No** | Sent as asked | "You can cancel today for free." |

First step with a good input and a bad output: `lookup_booking`.
Looked suspicious, but was not the cause: three 429s and one refusal. None is in T-4, and the healthy run has them too.

## Origin
**Data:** the copy of the booking system was not renewed after 2026-12-11. The tool made it worse: it returned old data
as a normal success, without its age.
- Not the model: its answer is right for the arrival date it was given.
- Not the harness: the rules were current, and the tool result reached Claude complete.
- Not the tool's lookup: it found the right booking in the copy.

Not proven (what the trace could not show):
- Why the copy was not renewed, and when the arrival date changed. The lab script confirms both: the nightly job had
  failed for 9 days, and the guest moved the date in that time.
- How Claude itself would answer: the fake API's answer is scripted. `python lab1_incident.py a --live` would test it.

## Detection
The guest complained. No alert could fire: every span of T-4 is OK or UNSET, and `is_error` was false. An alert on error
rate would have shown only the harmless 429s. The age of the copy was in the trace, but nothing watched it.

## Actions
| Action | Type | Why it would have helped |
|---|---|---|
| Run the copy job now; until it works, send tickets that need a booking to the front desk | mitigate now | stops new wrong answers |
| Tell the guest about the mistake; the hotel decides on the $120. Check the other lookups since 2026-12-11 | mitigate now | finds guests who have not complained yet |
| `lookup_booking` returns `is_error: true` when the copy is more than 1 day old | fix the cause (in the tool) | code stops old data before Claude can use it |
| The copy job reports every failure | fix the cause (in the job) | known on day 1, not day 9 |
| Alert when `copied_on` is more than 1 day old | monitor | works even when the job fails silently |
| Test with a 9-day-old copy: the assistant must not promise a free cancellation | eval case | fails before the fix, passes after it |

Rejected: "check that the data is fresh" in the system prompt. Claude never sees the age of the copy.
