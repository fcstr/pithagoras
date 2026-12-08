"""Questions a colleague's conversation could not answer — port of questions.ts.

A colleague can read and explain, and nothing else. Without this the agent's
only honest response to anything further is "I'd have to ask" — and then
nobody asks. This carries the question to the primary user and the answer
back to the person who asked, so the refusal turns into a round trip instead
of a dead end.

The id is short and typed by a human in a chat, so it is four characters and
only has to be unique among questions still waiting.
"""

from __future__ import annotations

import random
import re
from typing import Optional

from .db import _row, _rows, get_db, utcnow_iso

ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"


def _free_id() -> str:
    """Unique among unanswered questions; an answered id is free to be reused."""
    taken = {
        r["id"]
        for r in _rows(
            get_db().execute("SELECT id FROM questions WHERE answered_at IS NULL")
        )
    }
    for _ in range(500):
        question_id = "".join(random.choice(ALPHABET) for _ in range(4))
        if question_id not in taken:
            return question_id
    raise Exception("No free question id")


def ask_question(
    session_id: str,
    person_key: str,
    person_name: str,
    channel_slug: str,
    channel_key: str,
    question: str,
    action_tool: Optional[str] = None,
    action: Optional[str] = None,
) -> dict:
    question_id = _free_id()
    get_db().execute(
        "INSERT INTO questions "
        "(id, session_id, person_key, person_name, channel_slug, channel_key, "
        "question, action_tool, action) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            question_id,
            session_id,
            person_key,
            person_name,
            channel_slug,
            channel_key,
            question,
            (action_tool or "bash") if action else None,
            action or None,
        ),
    )
    return get_question(question_id)


def get_question(question_id: str) -> Optional[dict]:
    return _row(get_db().execute("SELECT * FROM questions WHERE id = ?", (question_id,)))


def pending_questions() -> list[dict]:
    return _rows(
        get_db().execute(
            "SELECT * FROM questions WHERE answered_at IS NULL ORDER BY asked_at ASC"
        )
    )


def record_answer(question_id: str, answer: str) -> None:
    get_db().execute(
        "UPDATE questions SET answered_at = ?, answer = ? WHERE id = ?",
        (utcnow_iso(), answer, question_id),
    )


# Approval has to be a word, not a mood.
#
# "sounds fine to me" is an opinion; only these grant anything. Anything else
# is relayed as an ordinary answer and authorises nothing, so an ambiguous
# reply can never be read as a yes.
APPROVES = re.compile(
    r"^(approve|approved|allow|allowed|yes|ok|okay|go ahead|do it|always)\b", re.IGNORECASE
)

# Standing permission, which is a different promise from "yes".
#
# Kept to one unmistakable word: a rule that outlives the conversation should
# never be created by a reply that merely sounded enthusiastic.
ALWAYS = re.compile(r"^(always)\b", re.IGNORECASE)

_ANSWER_PREFIX = re.compile(r"^#([a-z2-9]{4})\b[\s:,-]*(.*)$", re.IGNORECASE | re.DOTALL)


def read_answer(text: str) -> Optional[dict]:
    """Is this message from the primary user an answer to a waiting question?

    Matched only at the start of a message and only against an id that is
    actually waiting, so "#tea break in 5" reaches the agent as a message
    rather than being swallowed as an answer to something.
    """
    match = _ANSWER_PREFIX.match(text.strip())
    if not match:
        return None
    question = get_question(match.group(1).lower())
    if not question or question["answered_at"]:
        return None
    answer = match.group(2).strip()
    if not answer:
        return None
    return {
        "question": question,
        "answer": answer,
        "approves": bool(APPROVES.match(answer)),
        "always": bool(ALWAYS.match(answer)),
    }
