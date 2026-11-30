"""Reporting back from a routine — port of the pure parts of pi/report-tool.ts.

A routine runs with nobody watching: its account of what it did lands in
`last_output`, which is only seen by someone who goes looking. This is the
way out — the agent decides a run is worth telling you about and says so
through a channel you already use.

The agent chooses *whether* and *what*; it does not choose *where*. The
destination is configuration, so a routine cannot start messaging somewhere
it was never pointed at.

The `report` tool itself is registered through pi's JS-only SDK (see
sdk-client.ts) and has no Python equivalent; what remains here is the
destination resolution and the prompt framing, which the routine supervisor
needs.
"""

from __future__ import annotations

from typing import Optional

from .db import _row, get_db, get_default_report_to


def report_to_for(slug: Optional[str]) -> Optional[dict]:
    """A routine's own destination, or the portal default.

    None inherits. An empty string is an explicit "this one never reports",
    which is why it is distinguished from NULL rather than treated as unset.
    """
    if not slug:
        return get_default_report_to()
    row = _row(get_db().execute("SELECT * FROM routines WHERE slug = ?", (slug,)))
    if row is None:
        return get_default_report_to()
    if row["report_channel"] == "":
        return None
    if row["report_channel"] and row["report_target"]:
        return {"channel": row["report_channel"], "target": row["report_target"]}
    return get_default_report_to()


def report_framing(to: Optional[dict]) -> str:
    """What the routine prompt says about reporting, or nothing when it cannot.

    The first version of this sat next to "finish with a short account of what
    you did", and the model kept satisfying that by writing the account as text
    and never calling the tool — it had no way to know that text is stored and
    read by nobody. Saying so explicitly is the difference between the tool
    being used and being ignored.
    """
    if not to:
        return ""
    return "\n".join(
        [
            "That account is filed and read by nobody. Calling the report tool is the only",
            f'way anything reaches a person — it sends to the "{to["channel"]}" channel.',
            "So: if this run turned up something worth knowing — what you found, what you",
            "changed, anything that needs a decision — end by calling report. Writing it out",
            "instead is the same as saying nothing.",
            "Skip the call when the run really was uneventful: a report that says nothing",
            "happened trains people to ignore the next one.",
        ]
    )
