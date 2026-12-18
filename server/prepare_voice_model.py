#!/usr/bin/env python3
"""Download DSH-pinned local SenseVoice assets and verify their hashes."""
from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from pathlib import Path

ASSETS = Path("/opt/dsh/node_modules/@deepseek-ai/dsh-experimental-speech-to-text-sensevoice/runtime/assets.json")
DATA_ROOT = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")) / "speech-to-text" / "sensevoice" / "models"
MODEL_ROOT = DATA_ROOT / "sensevoice-onnx"
VAD_ROOT = DATA_ROOT / "silero"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(asset: dict, root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    target = root / asset["name"]
    if target.exists() and target.stat().st_size == asset["bytes"] and digest(target) == asset["sha256"]:
        print(f"verified {asset['name']}", flush=True)
        return
    # Keep revision-pinned upstream paths; only the download origin changes.
    from urllib.parse import urlparse
    path = urlparse(asset["url"]).path
    last_error = None
    for origin in ("https://hf-mirror.com", "https://huggingface.co"):
        url = origin + path
        tmp = target.with_suffix(target.suffix + ".part")
        try:
            print(f"downloading {asset['name']} from {origin}", flush=True)
            request = urllib.request.Request(url, headers={"User-Agent": "wechat-local-voice/1.0"})
            h = hashlib.sha256()
            total = 0
            with urllib.request.urlopen(request, timeout=60) as response, open(tmp, "wb") as out:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > asset["bytes"]:
                        raise RuntimeError("asset exceeds pinned size")
                    h.update(chunk)
                    out.write(chunk)
            if total != asset["bytes"] or h.hexdigest() != asset["sha256"]:
                raise RuntimeError("asset integrity check failed")
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
            print(f"installed {asset['name']} ({total} bytes)", flush=True)
            return
        except Exception as exc:
            last_error = exc
            tmp.unlink(missing_ok=True)
            print(f"source failed for {asset['name']}: {type(exc).__name__}", flush=True)
    raise RuntimeError(f"unable to fetch {asset['name']}: {last_error}")


def main() -> None:
    lock = json.loads(ASSETS.read_text())
    fetch(lock["models"]["int8"], MODEL_ROOT)
    fetch(lock["tokens"], MODEL_ROOT)
    fetch(lock["vad"], VAD_ROOT)
    print("local voice model ready", flush=True)


if __name__ == "__main__":
    main()
