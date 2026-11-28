"""Regenerate the synthetic audio fixtures. Run by hand (not by pytest):

    thermal-run -- .venv/bin/python tests/voice/make_fixtures.py

Everything is machine made: a sine tone, and speech from the local espeak-ng synthesiser. No person is recorded.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
OUT = HERE.parent / "fixtures" / "audio"
PHRASE = "Remind me to ring the vet tomorrow morning."


def main() -> int:
    from voicehelpers import wav_bytes

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "tone_3s.wav").write_bytes(wav_bytes(3.0))
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.wav"
        subprocess.run(["espeak-ng", "-v", "en-us", "-s", "150", "-w", str(raw), PHRASE], check=True)
        import av

        for suffix, fmt, codec in (("wav", "wav", "pcm_s16le"), ("webm", "webm", "libopus")):
            with av.open(str(raw)) as src, av.open(str(OUT / f"speech_vet.{suffix}"), "w", format=fmt) as dst:
                stream = dst.add_stream(codec, rate=16000 if suffix == "wav" else 48000, layout="mono")
                resampler = av.AudioResampler(
                    format="s16" if suffix == "wav" else "flt", layout="mono", rate=stream.rate
                )
                for frame in src.decode(audio=0):
                    for out in resampler.resample(frame):
                        for packet in stream.encode(out):
                            dst.mux(packet)
                for packet in stream.encode(None):
                    dst.mux(packet)
    for p in sorted(OUT.iterdir()):
        print(p.name, p.stat().st_size)
    return 0


if __name__ == "__main__":
    sys.exit(main())
