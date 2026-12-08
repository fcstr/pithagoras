"""A small five-field cron matcher — port of routines/cron.ts.

No dependency for this: the grammar that matters here is `*`, `*/n`, ranges,
lists and plain numbers, which is a page of code. Seconds are not supported —
a routine that runs a language model has no business firing every second.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

SHORTHANDS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}

FIELDS = [
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 6),
]


def _parse_field(raw: str, minimum: int, maximum: int, label: str) -> set[int]:
    values: set[int] = set()
    for part in raw.split(","):
        piece = part.strip()
        if not piece:
            raise Exception(f"Empty {label}")

        # TS destructures piece.split("/") — parts beyond the second are ignored.
        halves = piece.split("/")
        range_text, step_text = halves[0], (halves[1] if len(halves) > 1 else None)
        try:
            step = 1 if step_text is None else int(step_text)
        except ValueError:
            step = 0
        if step < 1:
            raise Exception(f'Bad step in {label}: "{piece}"')

        if range_text == "*":
            from_, to = minimum, maximum
        elif "-" in range_text:
            try:
                a_text, b_text = range_text.split("-")[:2]
                from_, to = int(a_text), int(b_text)
            except ValueError:
                raise Exception(f'Bad range in {label}: "{piece}"')
        else:
            try:
                n = int(range_text)
            except ValueError:
                raise Exception(f'Bad {label}: "{piece}"')
            from_, to = (n, n) if step_text is None else (n, maximum)

        if from_ < minimum or to > maximum or from_ > to:
            raise Exception(
                f'{label} out of range in "{piece}" — expected {minimum}-{maximum}'
            )
        values.update(range(from_, to + 1, step))
    return values


class Cron:
    def __init__(self, expression: str, fields: list[set[int]]) -> None:
        self.expression = expression
        self.fields = fields


def parse_cron(input: str) -> Cron:  # noqa: A002 - TS name
    """Throws with a readable reason, which is what the UI shows."""
    expression = SHORTHANDS.get(input.strip().lower(), input).strip()
    parts = expression.split()
    if len(parts) != 5:
        raise Exception(
            f'Expected five fields (minute hour day month weekday), got {len(parts)}. '
            'Try "0 9 * * *" or "@daily".'
        )
    return Cron(
        expression,
        [_parse_field(raw, FIELDS[i][1], FIELDS[i][2], FIELDS[i][0]) for i, raw in enumerate(parts)],
    )


def is_valid_cron(input: str) -> Optional[str]:  # noqa: A002 - TS name
    try:
        parse_cron(input)
        return None
    except Exception as error:
        return str(error)


def _matches(cron: Cron, at: datetime) -> bool:
    minute, hour, dom, month, dow = cron.fields
    if at.minute not in minute:
        return False
    if at.hour not in hour:
        return False
    if at.month not in month:
        return False

    # cron's long-standing oddity: with both day fields restricted, either one
    # matching is enough. Restricting only one means that one must match.
    dom_any = len(dom) == 31
    dow_any = len(dow) == 7
    dom_hit = at.day in dom
    # TS getDay(): Sunday=0..Saturday=6; Python weekday(): Monday=0..Sunday=6.
    dow_hit = (at.weekday() + 1) % 7 in dow

    if dom_any and dow_any:
        return True
    if dom_any:
        return dow_hit
    if dow_any:
        return dom_hit
    return dom_hit or dow_hit


def next_run(cron: Cron, from_: Optional[datetime] = None) -> Optional[datetime]:
    """The next firing strictly after `from`.

    Minute by minute rather than solving it arithmetically — a year of minutes
    is half a million cheap comparisons, run once when a routine is saved.
    """
    at = (from_ or datetime.now()).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = at + timedelta(days=366)
    while at <= limit:
        if _matches(cron, at):
            return at
        at += timedelta(minutes=1)
    # A schedule like "30 2 30 2 *" — half past two on the 30th of February.
    return None


def is_due(cron: Cron, now: datetime, since: Optional[datetime]) -> bool:
    """Whether a routine that last ran at `since` is due at `now`."""
    # Cron fields are wall-clock, so match in local time — Date methods in the
    # TS are local too. The `since` comparison is absolute (both aware).
    at = now.astimezone().replace(second=0, microsecond=0)
    if not _matches(cron, at):
        return False
    # The tick runs more often than once a minute, so without this a routine
    # fires repeatedly for the whole minute it is due.
    return since is None or since < at
