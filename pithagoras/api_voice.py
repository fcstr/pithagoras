"""Voice: presets, the managed add-on, transcription and speech — port of
api/voice.ts.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Optional

from . import voice_service
from .db import get_db, get_stored_settings
from .httpd import App, Response, error_response
from .voice_leases import VoiceLeases
from .voice_presets import add_voice, delete_voice, list_voices, read_voice

DEFAULT_VAD = {
    "positiveSpeechThreshold": 0.65,
    "negativeSpeechThreshold": 0.35,
    "minSpeechMs": 256,
    "preSpeechPadMs": 320,
    "redemptionMs": 1000,
}

_LANGUAGES = (
    "auto", "en", "hi", "bn", "ta", "te", "mr", "gu", "kn", "ml", "ur",
    "zh", "ja", "ko", "es", "fr", "de", "it", "pt", "ar", "ru",
)


def config() -> dict:
    stored = get_stored_settings()
    if stored.get("voice"):
        return {
            "voice": "design",
            "language": "auto",
            "cfgScale": 4,
            **json.loads(stored["voice"]),
        }
    return {
        "voice": "design",
        "language": "auto",
        "cfgScale": 4,
        "enabled": False,
        "whisperUrl": "http://127.0.0.1:8178/inference",
        "breezeUrl": "http://127.0.0.1:7860/v1/audio/speech",
        "instruction": "A warm, clear English voice with a calm, conversational delivery.",
    }


def validate_config(value: dict) -> dict:
    if not isinstance(value.get("enabled"), bool):
        raise Exception("enabled must be a boolean")
    from urllib.parse import urlsplit

    for key in ("whisperUrl", "breezeUrl"):
        url = value.get(key)
        if not isinstance(url, str):
            raise Exception(f"{key} is required")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise Exception(f"{key} must be an HTTP URL without credentials or a fragment")
    instruction = value.get("instruction")
    if (
        not isinstance(instruction, str)
        or not instruction.strip()
        or len(instruction) > 1000
    ):
        raise Exception("Provide a voice description of 1–1000 characters")
    voice = value.get("voice") or "design"
    if not isinstance(voice, str):
        raise Exception("Choose a speaking voice")
    if voice not in ("design", "aria"):
        read_voice(voice)  # raises when the preset does not exist
    language = value.get("language") or "auto"
    if language not in _LANGUAGES:
        raise Exception("Choose a supported input language")
    cfg_scale = value.get("cfgScale", 4)
    if cfg_scale not in (1, 4):
        raise Exception("Choose fast or expressive speech generation")
    runtime = value.get("runtime") or "breeze"
    if runtime not in ("breeze", "audio-cpp"):
        raise Exception("Choose a supported speech runtime")
    vad = {**DEFAULT_VAD, **(value.get("vad") or {})}
    for key, minimum, maximum in (
        ("positiveSpeechThreshold", 0.01, 1),
        ("negativeSpeechThreshold", 0, 0.99),
        ("minSpeechMs", 64, 2000),
        ("preSpeechPadMs", 0, 1000),
        ("redemptionMs", 200, 3000),
    ):
        field = vad.get(key)
        if not isinstance(field, (int, float)) or not (minimum <= field <= maximum):
            raise Exception(f"Invalid VAD {key}: expected {minimum}–{maximum}")
    if vad["negativeSpeechThreshold"] >= vad["positiveSpeechThreshold"]:
        raise Exception("Speech-end threshold must be lower than speech-start threshold")
    return {
        "vad": vad,
        "lazyLoad": value.get("lazyLoad") is not False,
        "runtime": runtime,
        "voice": voice,
        "language": language,
        "cfgScale": cfg_scale,
        "enabled": value["enabled"],
        "whisperUrl": value["whisperUrl"].strip(),
        "breezeUrl": value["breezeUrl"].strip(),
        "instruction": instruction.strip(),
    }


def pcm_wav(pcm: bytes) -> bytes:
    if not pcm or len(pcm) % 2:
        raise Exception("Breeze returned invalid PCM audio")
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        24000,
        48000,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


def _managed_voice() -> bool:
    return config().get("runtime") == "audio-cpp" and config().get("breezeUrl") == (
        voice_service.BREEZE_URL
    )


_leases = VoiceLeases(
    lambda: voice_service.model_action("load"), lambda: voice_service.model_action("unload")
)


def _connect_managed_voice() -> dict:
    saved = {
        **config(),
        "enabled": True,
        "runtime": "audio-cpp",
        "whisperUrl": voice_service.WHISPER_URL,
        "breezeUrl": voice_service.BREEZE_URL,
    }
    get_db().execute(
        "INSERT INTO settings (key, value) VALUES ('voice', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (json.dumps(saved),),
    )
    return {**saved, "managed": True}


def _maintain_managed_voice() -> None:
    # Also reconciles running legacy containers after portal updates, without
    # requiring the settings modal to be opened. Stopped add-ons stay stopped.
    state = voice_service.status()
    if get_stored_settings().get("voice_setup_pending") == "1" and state["state"] == "running":
        _connect_managed_voice()
        get_db().execute("DELETE FROM settings WHERE key = 'voice_setup_pending'")
    if _managed_voice():
        _leases.sweep(config().get("lazyLoad") is not False)


def start_maintenance() -> None:
    """The 30s lease sweep. Started with the portal."""

    def loop() -> None:
        while True:
            try:
                _maintain_managed_voice()
            except Exception as error:
                print(f"[voice] maintenance: {error}")
            time.sleep(30)

    threading.Thread(target=loop, daemon=True).start()


def _multipart(
    fields: dict[str, object], files: dict[str, tuple[str, bytes, str]]
) -> tuple[str, bytes]:
    """A multipart/form-data body; stdlib has no encoder for one."""
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    for name, (filename, data, content_type) in files.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'.encode()
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return boundary, b"".join(parts)


def voice_routes(app: App) -> None:
    @app.get("/api/voice/presets")
    def presets_get(req):
        return list_voices()

    @app.post("/api/voice/presets")
    def presets_post(req):
        try:
            return add_voice(req.json or {})
        except Exception as error:
            return error_response(400, str(error))

    @app.get("/api/voice/presets/:id/audio")
    def preset_audio(req):
        try:
            row = read_voice(req.params["id"])
            if not row.get("audio"):
                return Response(404)
            return Response(
                200,
                bytes(row["audio"]),
                {"Cache-Control": "no-store"},
                "audio/wav",
            )
        except Exception:
            return Response(404)

    @app.delete("/api/voice/presets/:id")
    def preset_delete(req):
        try:
            delete_voice(req.params["id"])
            return {"ok": True}
        except Exception as error:
            return error_response(404, str(error))

    @app.get("/api/voice/install")
    def install_status(req):
        try:
            state = voice_service.status()
            if state["state"] == "running" and get_stored_settings().get("voice_setup_pending") == "1":
                _connect_managed_voice()
                get_db().execute("DELETE FROM settings WHERE key = 'voice_setup_pending'")
            return state
        except Exception as error:
            return error_response(503, str(error))

    def _setup_action(action):
        def handler(req):
            try:
                getattr(voice_service, action)()
                if action != "stop":
                    get_db().execute(
                        "INSERT INTO settings (key, value) VALUES ('voice_setup_pending', '1') "
                        "ON CONFLICT(key) DO UPDATE SET value = '1'"
                    )
                else:
                    get_db().execute("DELETE FROM settings WHERE key = 'voice_setup_pending'")
                return {"ok": True}
            except Exception as error:
                return error_response(400, str(error))

        return handler

    for action in ("install", "start", "stop"):
        app.add("POST", f"/api/voice/{action}", _setup_action(action))

    @app.post("/api/voice/connect")
    def voice_connect(req):
        try:
            if voice_service.status()["state"] != "running":
                raise Exception("Wait for voice setup to finish before connecting")
            return _connect_managed_voice()
        except Exception as error:
            return error_response(400, str(error))

    @app.get("/api/voice")
    def voice_get(req):
        return {
            **config(),
            "managed": _managed_voice(),
            "comparison": os.environ.get("VOICE_COMPARISON") == "true",
            "statusSpeech": os.environ.get("VOICE_STATUS_SPEECH") != "false",
            "ttsPrefetch": os.environ.get("VOICE_TTS_PREFETCH") == "true",
            "sentenceChunks": os.environ.get("VOICE_SENTENCE_CHUNKS") == "true",
            "pipelineMode": (
                "sequential"
                if os.environ.get("VOICE_PIPELINE_MODE") == "sequential"
                else "parallel"
            ),
        }

    @app.put("/api/voice")
    def voice_put(req):
        try:
            saved = validate_config(req.json or {})
            get_db().execute(
                "INSERT INTO settings (key, value) VALUES ('voice', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(saved),),
            )
            return saved
        except Exception as error:
            return error_response(400, str(error))

    def _voice_gate(req):
        """The per-session voice routes all require voice enabled and the session."""
        if not config().get("enabled"):
            return error_response(409, "Enable Voice in Settings → Add-ons first")
        if not get_db().execute(
            "SELECT id FROM sessions WHERE id = ?", (req.params["id"],)
        ).fetchone():
            return error_response(404, "Session not found")
        return None

    @app.post("/api/sessions/:id/voice/connection")
    def voice_connection(req):
        gate = _voice_gate(req)
        if gate:
            return gate
        body = req.json or {}
        client, active = body.get("client"), body.get("active")
        if (
            not isinstance(client, str)
            or not client
            or len(client) > 100
            or not isinstance(active, bool)
        ):
            return error_response(400, "A client ID and active flag are required")
        if not _managed_voice():
            return {"managed": False}
        try:
            key = f'{req.params["id"]}:{client}'
            if active:
                _leases.acquire(key)
            else:
                _leases.release(key, config().get("lazyLoad") is not False)
            return {"managed": True}
        except Exception as error:
            return error_response(503, str(error))

    @app.post("/api/sessions/:id/voice/transcribe")
    def voice_transcribe(req):
        gate = _voice_gate(req)
        if gate:
            return gate
        body = req.body
        if len(body) < 44 or body[:4] != b"RIFF":
            return error_response(400, "A WAV recording is required")
        boundary, payload = _multipart(
            {"response_format": "json", "language": config().get("language", "auto")},
            {"file": ("recording.wav", body, "audio/wav")},
        )
        upstream_req = urllib.request.Request(
            config()["whisperUrl"],
            data=payload,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(upstream_req, timeout=120) as upstream:
                result = json.loads(upstream.read())
            if not isinstance(result.get("text"), str):
                raise Exception("Whisper returned no transcript")
            return Response(
                200,
                json.dumps({"text": result["text"].strip()}).encode(),
                {"Server-Timing": f"whisper_upstream;dur={(time.monotonic() - started) * 1000:.1f}"},
                "application/json",
            )
        except urllib.error.HTTPError as error:
            return error_response(502, f"Whisper returned HTTP {error.code}")
        except Exception as error:
            return error_response(502, str(error))

    @app.post("/api/sessions/:id/voice/speech")
    def voice_speech(req):
        gate = _voice_gate(req)
        if gate:
            return gate
        started = time.monotonic()
        text = (req.json or {}).get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 600:
            return error_response(400, "Speech text must contain 1–600 characters")
        settings = config()
        instruction = settings["instruction"]

        native: dict = {
            "model": "breeze",
            "input": text,
            "stream": True,
            "stream_format": "audio",
            "response_format": "pcm",
            "options": {
                "instruction": instruction,
                "guidance_scale": str(settings["cfgScale"]),
                "seed": "42",
                "stream_frames_per_event": "8",
                "stream_lookahead_margin": "4",
            },
        }
        fields: dict[str, object] = {
            "text": text,
            "instruction": instruction,
            "cfg_scale": str(settings["cfgScale"]),
        }
        files: dict[str, tuple[str, bytes, str]] = {}

        try:
            voice = settings.get("voice")
            if voice not in ("design", "aria"):
                preset = read_voice(voice)
                fields["instruction"] = preset["instruction"]
                native["options"]["instruction"] = preset["instruction"]
                if preset.get("audio"):
                    audio = bytes(preset["audio"])
                    files["ref_audio"] = ("reference.wav", audio, "audio/wav")
                    fields["ref_text"] = preset["transcript"]
                    native["voice_ref"] = {
                        "type": "base64",
                        "data": base64.b64encode(audio).decode(),
                    }
                    native["reference_text"] = preset["transcript"]
            if voice == "aria":
                directory = os.path.join(os.environ.get("DATA_DIR", "./data"), "voices")
                try:
                    with open(os.path.join(directory, "aria.wav"), "rb") as handle:
                        audio = handle.read()
                    with open(os.path.join(directory, "aria.txt"), encoding="utf8") as handle:
                        transcript = handle.read()
                except OSError:
                    raise Exception(
                        "Install the Aria reference audio and transcript in the portal "
                        "voices directory"
                    )
                if not audio or not transcript.strip():
                    raise Exception("Aria reference audio and transcript must not be empty")
                files["ref_audio"] = ("aria.wav", audio, "audio/wav")
                fields["ref_text"] = transcript.strip()
                native["voice_ref"] = {
                    "type": "base64",
                    "data": base64.b64encode(audio).decode(),
                }
                native["reference_text"] = transcript.strip()

            native_mode = settings.get("runtime") == "audio-cpp"
            if native_mode:
                payload = json.dumps(native).encode()
                content_type = "application/json"
            else:
                boundary, payload = _multipart(fields, files)
                content_type = f"multipart/form-data; boundary={boundary}"

            # Cancellation may leave Breeze finishing its current GPU
            # operation. Keep one browser request pending instead of exposing
            # normal contention.
            busy_ms = 0.0
            while True:
                attempt = time.monotonic()
                upstream_req = urllib.request.Request(
                    settings["breezeUrl"],
                    data=payload,
                    headers={"Content-Type": content_type},
                    method="POST",
                )
                try:
                    upstream = urllib.request.urlopen(upstream_req, timeout=120)
                    break
                except urllib.error.HTTPError as error:
                    if error.code != 409:
                        raise Exception(f"Breeze returned HTTP {error.code}")
                    error.close()
                    busy_ms += (time.monotonic() - attempt) * 1000
                    time.sleep(0.75)

            content_header = upstream.headers.get("content-type") or ""
            if not content_header.startswith("audio/pcm") and not (
                native_mode and content_header.startswith("application/octet-stream")
            ):
                upstream.close()
                raise Exception("Expected PCM audio from the Breeze API")
            rate = upstream.headers.get("x-sample-rate")
            if rate and rate != "24000":
                upstream.close()
                raise Exception(f"Unsupported Breeze sample rate: {rate}")

            wants_pcm = (req.headers.get("accept") or "") == "audio/pcm"
            if wants_pcm:
                req.handler.send_response(200)
                headers = {
                    "Content-Type": "audio/pcm",
                    "X-Sample-Rate": "24000",
                    "X-Sample-Format": "s16le",
                    "Cache-Control": "no-store",
                    "X-Accel-Buffering": "no",
                    "Server-Timing": (
                        f"tts_headers;dur={(time.monotonic() - started) * 1000:.1f}, "
                        f"tts_busy;dur={busy_ms:.1f}"
                    ),
                }
                if native_mode:
                    headers["X-Voice-Streaming"] = "true"
                for key, value in headers.items():
                    req.handler.send_header(key, value)
                # Close-delimited: the stream has no known length, and the
                # handler speaks HTTP/1.1 where a body without framing never
                # ends.
                req.handler.send_header("Connection", "close")
                req.handler.end_headers()
                req.handler.close_connection = True
                received = 0
                try:
                    while True:
                        chunk = upstream.read1(65536)
                        if not chunk:
                            break
                        received += len(chunk)
                        if not req.write(chunk):
                            break
                finally:
                    upstream.close()
                if received and received % 2 == 0:
                    return None
                if not received:
                    # The failure is already half-told; the client sees the
                    # truncated stream and retries.
                    return None
                return None

            pcm = upstream.read()
            upstream.close()
            wav = pcm_wav(pcm)
            return Response(200, wav, {"Cache-Control": "no-store"}, "audio/wav")
        except Exception as error:
            return error_response(502, str(error))
