#!/usr/bin/env python3
"""SILK decoding, local SenseVoice transcription, and content-addressed cache."""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import wave
from pathlib import Path
from typing import Any

from media_resolver import MediaResolver

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("WECHAT_DATA_DIR", BASE_DIR / "data"))
VOICE_PYTHON = Path(os.environ.get(
    "WECHAT_VOICE_PYTHON", BASE_DIR / ".voice-venv" / "bin" / "python"
))
CACHE_DIR = Path(os.environ.get("WECHAT_VOICE_CACHE", DATA_DIR / "voice-cache"))
MODEL_DIR = Path(os.environ.get(
    "WECHAT_VOICE_MODEL_DIR",
    Path(os.environ.get("DSH_HOME", Path.home() / ".dsh"))
    / "speech-to-text" / "sensevoice" / "models" / "sensevoice-onnx",
))
VAD_PATH = Path(os.environ.get(
    "WECHAT_VOICE_VAD",
    MODEL_DIR.parent / "silero" / "silero_vad.onnx",
))


class VoiceTranscriber:
    def __init__(self, media: MediaResolver | None = None, cache_dir: str | Path | None = None):
        self.media = media or MediaResolver()
        self.cache_dir = Path(cache_dir) if cache_dir else None

    @property
    def cache_root(self) -> Path:
        return self.cache_dir or CACHE_DIR

    def _check_ready(self) -> None:
        missing = [str(p) for p in (VOICE_PYTHON, MODEL_DIR / "model.int8.onnx", MODEL_DIR / "tokens.txt") if not p.exists()]
        if missing:
            raise RuntimeError("voice runtime is not prepared; run prepare_voice_model.py and install pilk in .voice-venv")

    def ready(self) -> bool:
        """Return whether the local decoder and required recognition assets exist."""
        return all(p.is_file() for p in (
            VOICE_PYTHON,
            BASE_DIR / "voice_decode.py",
            BASE_DIR / "voice_worker.mjs",
            MODEL_DIR / "model.int8.onnx",
            MODEL_DIR / "tokens.txt",
        ))

    def _cache_path(self, sha256: str, language: str) -> Path:
        if not re.fullmatch(r"[a-z0-9_-]+", language):
            raise ValueError("invalid voice language")
        return self.cache_root / f"{sha256}.{language}.json"

    def _legacy_auto_cache_path(self, sha256: str) -> Path:
        return self.cache_root / f"{sha256}.json"

    def _decode(self, raw_path: Path, wav_path: Path) -> dict[str, Any]:
        if wav_path.exists():
            with wave.open(str(wav_path), "rb") as wav:
                if wav.getnchannels() == 1 and wav.getsampwidth() == 2 and wav.getframerate() == 16000 and wav.getnframes() > 0:
                    return {"wav_path": str(wav_path), "duration_seconds": wav.getnframes() / 16000}
        subprocess.run(
            [str(VOICE_PYTHON), str(BASE_DIR / "voice_decode.py"), str(raw_path), str(wav_path)],
            check=True, capture_output=True, text=True, timeout=120,
        )
        with wave.open(str(wav_path), "rb") as wav:
            return {"wav_path": str(wav_path), "duration_seconds": wav.getnframes() / 16000}

    def _recognize(self, wav_path: Path, language: str, threads: int) -> dict[str, Any]:
        result = subprocess.run(
            [
                "node", str(BASE_DIR / "voice_worker.mjs"), str(wav_path), str(MODEL_DIR),
                str(VAD_PATH), language, str(threads),
            ],
            check=True, capture_output=True, text=True, timeout=240,
        )
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise RuntimeError("local recognizer returned no result")
        return json.loads(lines[-1])

    def transcribe(self, parsed: dict[str, Any], language: str = "auto", threads: int = 4) -> dict[str, Any]:
        if parsed.get("kind") != "voice":
            return {"transcribed": False, "error": f"message_kind_is_{parsed.get('kind')}"}
        self._check_ready()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        lock_path = self.cache_root / ".transcribe.lock"
        with open(lock_path, "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                exported = self.media.export(parsed)
                if not exported.get("exported"):
                    return {"transcribed": False, "attachment": exported}
                sha256 = exported["sha256"]
                raw_path = Path(exported["export_path"])
                cache_path = self._cache_path(sha256, language)
                candidates = [cache_path]
                if language == "auto":
                    candidates.append(self._legacy_auto_cache_path(sha256))
                for candidate in candidates:
                    if not candidate.exists():
                        continue
                    cached = json.loads(candidate.read_text(encoding="utf-8"))
                    if Path(cached.get("wav_path", "")).exists():
                        return {**cached, "cached": True, "language": language, "attachment": exported}

                wav_path = raw_path.with_suffix(".wav")
                decoded = self._decode(raw_path, wav_path)
                recognized = self._recognize(wav_path, language, threads)
                result = {
                    "transcribed": bool(recognized.get("text")),
                    "text": recognized.get("text", ""),
                    "machine_transcription": True,
                    "cached": False,
                    "language": recognized.get("language", language),
                    "model": recognized.get("model", "SenseVoiceSmall-int8-local"),
                    "audio_sha256": sha256,
                    "raw_audio_path": str(raw_path),
                    "wav_path": str(wav_path),
                    "audio_seconds": recognized.get("audio_seconds", decoded["duration_seconds"]),
                    "inference_seconds": recognized.get("inference_seconds", 0),
                    "segments": recognized.get("segments", 0),
                    "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "attachment": exported,
                }
                if not result["text"]:
                    result["warning"] = "no_speech_or_unrecognized_audio"
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(tmp, 0o600)
                os.replace(tmp, cache_path)
                return result
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def transcribe_file(path: str, language: str = "auto") -> dict[str, Any]:
    """Small CLI helper for an already exported WAV; used by diagnostics."""
    transcriber = VoiceTranscriber()
    transcriber._check_ready()
    return transcriber._recognize(Path(path), language, 4)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("wav")
    parser.add_argument("--language", default="auto")
    args = parser.parse_args()
    print(json.dumps(transcribe_file(args.wav, args.language), ensure_ascii=False, indent=2))
