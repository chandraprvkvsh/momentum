"""`momentum transcribe <file>`: the same checks and engine as the web route, on a file you name. Prints the words."""

from __future__ import annotations

import sys
from pathlib import Path

from momentum.voice import service
from momentum.voice.audio import MAX_BYTES, content_type_for, detect_kind
from momentum.voice.types import AudioInvalid, Busy, EngineError, ModelMissing, Timeout, VoiceError

__all__ = ["transcribe_file"]


def transcribe_file(name: str) -> int:
    """Exit codes: 0 done (even when nothing was heard), 1 engine problem, 2 bad input, 3 model not installed."""
    path = Path(name)
    if not path.is_file():
        print(f"momentum transcribe: no such file: {name}", file=sys.stderr)
        return 2
    if path.stat().st_size > MAX_BYTES:
        print("momentum transcribe: that file is larger than 5 MB", file=sys.stderr)
        return 2
    with path.open("rb") as fh:
        data = fh.read(MAX_BYTES + 1)
    kind = detect_kind(data[:16])
    if kind is None:
        print("momentum transcribe: that does not look like a wav, webm, ogg or mp4 audio file", file=sys.stderr)
        return 2
    try:
        transcript = service.VoiceService(service.default_transcriber()).transcribe(data, content_type_for(kind))
    except ModelMissing as exc:
        print(f"momentum transcribe: {exc.public}", file=sys.stderr)
        return 3
    except AudioInvalid as exc:
        print(f"momentum transcribe: {exc.public}", file=sys.stderr)
        return 2
    except (EngineError, Busy, Timeout, VoiceError) as exc:
        print(f"momentum transcribe: {exc.public}", file=sys.stderr)
        return 1
    if not transcript.text.strip():
        print("Didn't catch anything.", file=sys.stderr)
        return 0
    print(transcript.text)
    return 0
