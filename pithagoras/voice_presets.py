"""Voice presets for the voice extension — port of voice-presets.ts.

A preset is either a designed voice (an instruction the TTS model follows)
or a clone (a reference recording plus the exact words spoken in it). The
reference WAV is validated here rather than in the API layer so a bad upload
can never reach the database.
"""

from __future__ import annotations

import base64
import binascii
import json
import struct
import uuid
from typing import Any, Optional

from .db import get_db


def _db():
    db = get_db()
    db.execute(
        "CREATE TABLE IF NOT EXISTS voice_presets ("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, "
        "instruction TEXT NOT NULL, transcript TEXT NOT NULL, audio BLOB)"
    )
    return db


def list_voices() -> list[dict]:
    return [
        dict(zip(("id", "name", "kind", "instruction", "transcript"), r))
        for r in _db()
        .execute(
            "SELECT id, name, kind, instruction, transcript "
            "FROM voice_presets ORDER BY name"
        )
        .fetchall()
    ]


def read_voice(voice_id: str) -> dict:
    row = _db().execute("SELECT * FROM voice_presets WHERE id = ?", (voice_id,)).fetchone()
    if row is None:
        raise Exception("Voice not found")
    cols = ("id", "name", "kind", "instruction", "transcript", "audio")
    return dict(zip(cols, row))


def _valid_reference_wav(audio: bytes) -> bool:
    """PCM, mono, 16-bit, 16 kHz, single data chunk — what the clone model wants."""
    return (
        32044 <= len(audio) <= 960044
        and audio[0:4] == b"RIFF"
        and audio[8:16] == b"WAVEfmt "
        and struct.unpack_from("<I", audio, 16)[0] == 16
        and struct.unpack_from("<H", audio, 20)[0] == 1
        and struct.unpack_from("<H", audio, 22)[0] == 1
        and struct.unpack_from("<I", audio, 24)[0] == 16000
        and struct.unpack_from("<H", audio, 34)[0] == 16
        and audio[36:40] == b"data"
        and struct.unpack_from("<I", audio, 40)[0] == len(audio) - 44
        and len(audio) % 2 == 0
    )


def add_voice(value: dict) -> dict:
    name = value.get("name", "").strip() if isinstance(value.get("name"), str) else ""
    instruction = (
        value.get("instruction", "").strip() if isinstance(value.get("instruction"), str) else ""
    )
    transcript = (
        value.get("transcript", "").strip() if isinstance(value.get("transcript"), str) else ""
    )
    if not name or len(name) > 100:
        raise Exception("Enter a voice name of 1–100 characters")
    if value.get("kind") not in ("design", "clone"):
        raise Exception("Choose a designed voice or reference clone")
    if not instruction or len(instruction) > 1000:
        raise Exception("Describe the voice in 1–1000 characters")
    audio: Optional[bytes] = None
    if value["kind"] == "clone":
        if not transcript or len(transcript) > 4000:
            raise Exception(
                "Enter the exact words spoken in the reference (up to 4,000 characters)"
            )
        raw = value.get("audio")
        if not isinstance(raw, str) or len(raw) > 1300000:
            raise Exception("Upload a reference recording of 1–30 seconds")
        try:
            audio = base64.b64decode(raw)
        except binascii.Error:
            audio = b""
        if not _valid_reference_wav(audio):
            raise Exception(
                "Invalid reference WAV; upload a 1–30 second audio clip using Settings"
            )
    voice_id = "voice-" + str(uuid.uuid4())
    _db().execute(
        "INSERT INTO voice_presets VALUES (?, ?, ?, ?, ?, ?)",
        (voice_id, name, value["kind"], instruction, transcript, audio),
    )
    return {
        "id": voice_id,
        "name": name,
        "kind": value["kind"],
        "instruction": instruction,
        "transcript": transcript,
    }


def delete_voice(voice_id: str) -> None:
    read_voice(voice_id)
    db = _db()
    db.execute("BEGIN")
    try:
        row = db.execute("SELECT value FROM settings WHERE key = 'voice'").fetchone()
        if row is not None:
            config = json.loads(row[0])
            if config.get("voice") == voice_id:
                config["voice"] = "design"
                db.execute(
                    "UPDATE settings SET value = ? WHERE key = 'voice'",
                    (json.dumps(config),),
                )
        db.execute("DELETE FROM voice_presets WHERE id = ?", (voice_id,))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
