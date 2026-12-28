"""Voice input: `POST /voice` takes one short recording and returns text for the capture box. Nothing is stored.

The recording is the request body itself (not multipart), so the framework never spools audio to a temp file
and the size cap is enforced while reading. The CSRF token travels in `X-CSRF-Token`; Host and Origin are checked
by the security middleware before this code runs. The transcript passes the same safety gate as typed text,
then (only if the person asked) the `voice_cleanup` task. It is returned for editing; parsing happens only when
the person submits the text through the normal capture form with source `voice`.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from momentum import safety
from momentum.llm import injection, tasks
from momentum.services import capture
from momentum.voice import service as voice_service
from momentum.voice.audio import MAX_BYTES, MAX_SECONDS, kind_for_content_type
from momentum.voice.review import build_chips
from momentum.voice.types import AudioInvalid, VoiceError
from momentum.web.core import session

router = APIRouter()
log = logging.getLogger(__name__)
EMPTY_MESSAGE = "Didn't catch anything; nothing was saved."
CLEANUP_HEADER = "x-voice-cleanup"


def _error(exc: VoiceError) -> JSONResponse:
    return JSONResponse({"status": "error", "code": exc.code, "message": exc.public}, status_code=exc.status)


def _held(request: Request) -> JSONResponse:
    """Fixed supportive copy. The transcript is not returned, stored or logged."""
    return JSONResponse({"status": "held", "message": safety.crisis_copy(request.app.state.ctx.region).text})


@router.get("/voice/status")
def voice_status(request: Request) -> JSONResponse:
    status = voice_service.service_for(request.app).transcriber.status()
    return JSONResponse(
        {
            "available": status.available,
            "message": None if status.available else status.message,
            "max_seconds": MAX_SECONDS,
            "max_bytes": MAX_BYTES,
        }
    )


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BYTES:
        raise AudioInvalid("too_large", 413, "That recording is too large (the limit is 5 MB).")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise AudioInvalid("too_large", 413, "That recording is too large (the limit is 5 MB).")
    return bytes(body)


def _screen(raw: str, request: Request) -> bool:
    """Code detector, then the model backstop: the same service call typed captures use. True means hold."""
    llm = request.app.state.ctx.llm
    if llm is None:
        return safety.detect_crisis(injection.sanitise_user_text(raw)).hit
    with session(request) as c:
        return capture.crisis_screen(c.db, raw, llm, c.now)


def _tidy(raw: str, request: Request) -> tuple[str, bool, list[str], bool]:
    """(text, cleaned, notices, held). Runs `voice_cleanup` through the same task code as everything else."""
    llm = request.app.state.ctx.llm
    if llm is None:
        return raw, False, ["Tidying needs the language model endpoint, so the words are shown as heard."], False
    try:
        result = tasks.voice_cleanup(raw, llm=llm, region=request.app.state.ctx.region)
    except Exception as exc:  # transport or programming error: keep what was heard
        log.warning("voice_cleanup raised %s", type(exc).__name__)
        return raw, False, ["Tidying was skipped, so the words are shown as heard."], False
    notices = [result.flag_notice] if result.flag_notice else []
    if result.status == "crisis":
        return "", False, [], True
    if result.used_raw or not result.text.strip():
        return raw, False, notices, False
    return result.text, True, notices, False


@router.post("/voice")
async def upload(request: Request) -> JSONResponse:
    content_type = request.headers.get("content-type", "")
    if kind_for_content_type(content_type) is None:
        return _error(AudioInvalid("wrong_type", 415, "That file type is not accepted. Send a short audio recording."))
    service = voice_service.service_for(request.app)
    status = service.transcriber.status()
    if not status.available:
        return JSONResponse({"status": "error", "code": "model_missing", "message": status.message}, status_code=503)
    try:
        body = await _read_body(request)
        transcript = await run_in_threadpool(service.transcribe, body, content_type)
    except VoiceError as exc:
        return _error(exc)
    raw = transcript.text
    if not raw.strip():
        return JSONResponse({"status": "empty", "message": EMPTY_MESSAGE})
    # Safety gate first, exactly as for typed text: code detector, then the model backstop, before voice_cleanup.
    if await run_in_threadpool(_screen, raw, request):
        return _held(request)
    text, cleaned = raw, False
    notices: list[str] = []
    if request.headers.get(CLEANUP_HEADER) == "1":
        text, cleaned, notices, held = await run_in_threadpool(_tidy, raw, request)
        if held:
            return _held(request)
    payload: dict[str, Any] = {
        "status": "ok",
        "raw": raw,
        "text": text,
        "cleaned": cleaned,
        "notices": notices,
        "chips": build_chips(transcript.segments),
        "duration_s": round(transcript.duration_s, 1),
    }
    return JSONResponse(payload)
