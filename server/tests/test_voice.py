#!/usr/bin/env python3
"""Voice transcription cache tests with synthetic media and mocked inference."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import voice_transcribe
from voice_transcribe import VoiceTranscriber


class FakeMedia:
    def __init__(self, root: Path):
        self.path = root / "sample.silk"
        self.path.write_bytes(b"\x02#!SILK_V3 synthetic")
        self.sha256 = hashlib.sha256(self.path.read_bytes()).hexdigest()

    def export(self, parsed):
        return {"exported": True, "export_path": str(self.path), "sha256": self.sha256, "size": self.path.stat().st_size}


class VoiceCacheTest(unittest.TestCase):
    def test_transcription_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as root_text:
            root = Path(root_text)
            media = FakeMedia(root)
            transcriber = VoiceTranscriber(media)
            transcriber._check_ready = lambda: None
            calls = {"recognize": 0}

            def decode(raw, wav):
                with wave.open(str(wav), "wb") as out:
                    out.setnchannels(1)
                    out.setsampwidth(2)
                    out.setframerate(16000)
                    out.writeframes(b"\x00\x00" * 1600)
                return {"wav_path": str(wav), "duration_seconds": 0.1}

            def recognize(wav, language, threads):
                calls["recognize"] += 1
                return {"text": "合成转写", "audio_seconds": 0.1, "inference_seconds": 0.01, "segments": 1, "language": language, "model": "test"}

            transcriber._decode = decode
            transcriber._recognize = recognize
            with patch.object(voice_transcribe, "CACHE_DIR", root / "cache"):
                first = transcriber.transcribe({"kind": "voice"})
                second = transcriber.transcribe({"kind": "voice"})
            self.assertTrue(first["transcribed"])
            self.assertFalse(first["cached"])
            self.assertTrue(second["cached"])
            self.assertEqual(second["text"], "合成转写")
            self.assertEqual(calls["recognize"], 1)

    def test_cache_is_separated_by_language(self) -> None:
        with tempfile.TemporaryDirectory() as root_text:
            root = Path(root_text)
            media = FakeMedia(root)
            transcriber = VoiceTranscriber(media)
            transcriber._check_ready = lambda: None
            calls = []

            def decode(raw, wav):
                wav.write_bytes(b"synthetic wav")
                return {"wav_path": str(wav), "duration_seconds": 0.1}

            def recognize(wav, language, threads):
                calls.append(language)
                return {"text": language, "language": language}

            transcriber._decode = decode
            transcriber._recognize = recognize
            with patch.object(voice_transcribe, "CACHE_DIR", root / "cache"):
                first = transcriber.transcribe({"kind": "voice"}, language="auto")
                second = transcriber.transcribe({"kind": "voice"}, language="en")
                third = transcriber.transcribe({"kind": "voice"}, language="en")
            self.assertEqual(first["language"], "auto")
            self.assertEqual(second["language"], "en")
            self.assertFalse(second["cached"])
            self.assertTrue(third["cached"])
            self.assertEqual(calls, ["auto", "en"])

    def test_non_voice_is_rejected(self) -> None:
        transcriber = VoiceTranscriber()
        result = transcriber.transcribe({"kind": "file"})
        self.assertFalse(result["transcribed"])
        self.assertIn("file", result["error"])


if __name__ == "__main__":
    unittest.main()
