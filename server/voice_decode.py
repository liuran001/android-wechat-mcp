#!/usr/bin/env python3
"""Decode a WeChat SILK payload to canonical 16 kHz mono PCM16 WAV."""
import sys
import wave
from pathlib import Path

import pilk


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: voice_decode.py <input.silk> <output.wav>")
    source, target = map(Path, sys.argv[1:])
    data = source.read_bytes()[:16]
    if not (data.startswith(b"\x02#!SILK_V3") or data.startswith(b"#!SILK_V3")):
        raise SystemExit("input is not SILK v3")
    tmp = target.with_suffix(target.suffix + ".tmp.wav")
    try:
        pilk.silk_to_wav(str(source), str(tmp), rate=16000)
        with wave.open(str(tmp), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != 16000 or wav.getnframes() <= 0:
                raise SystemExit("decoder produced an invalid WAV")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
