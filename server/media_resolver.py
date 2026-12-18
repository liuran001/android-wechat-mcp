#!/usr/bin/env python3
"""Resolve, identify, and safely export local WeChat attachment files."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from native_query import NativeQueryClient


_AVIF_BRANDS = {b"avif", b"avis"}
_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
_HEIF_BRANDS = {b"mif1", b"msf1"}
_M4A_BRANDS = {b"M4A "}
_MP4_BRANDS = {
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"iso7", b"iso8", b"iso9",
    b"avc1", b"mp41", b"mp42", b"dash",
}


def sniff(magic_hex: str) -> dict[str, str]:
    try:
        data = bytes.fromhex(magic_hex or "")
    except ValueError:
        data = b""
    if data.startswith(b"\xff\xd8\xff"):
        return {"format": "jpeg", "extension": ".jpg", "mime": "image/jpeg"}
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return {"format": "png", "extension": ".png", "mime": "image/png"}
    if data.startswith((b"GIF87a", b"GIF89a")):
        return {"format": "gif", "extension": ".gif", "mime": "image/gif"}
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return {"format": "webp", "extension": ".webp", "mime": "image/webp"}
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return {"format": "wav", "extension": ".wav", "mime": "audio/wav"}
    if len(data) >= 12 and data[4:8] == b"ftyp":
        major_brand = data[8:12]
        brands = {major_brand}
        brands.update(data[offset:offset + 4] for offset in range(16, len(data) - 3, 4))
        if brands & _AVIF_BRANDS:
            return {"format": "avif", "extension": ".avif", "mime": "image/avif"}
        if brands & _HEIC_BRANDS:
            return {"format": "heic", "extension": ".heic", "mime": "image/heic"}
        if major_brand == b"qt  ":
            return {"format": "quicktime", "extension": ".mov", "mime": "video/quicktime"}
        if brands & _M4A_BRANDS:
            return {"format": "m4a", "extension": ".m4a", "mime": "audio/mp4"}
        if brands & _MP4_BRANDS:
            return {"format": "mp4", "extension": ".mp4", "mime": "video/mp4"}
        if brands & _HEIF_BRANDS:
            return {"format": "heif", "extension": ".heif", "mime": "image/heif"}
        return {"format": "isobmff", "extension": "", "mime": "application/octet-stream"}
    if data.startswith(b"%PDF-"):
        return {"format": "pdf", "extension": ".pdf", "mime": "application/pdf"}
    if data.startswith(b"PK\x03\x04"):
        return {"format": "zip", "extension": ".zip", "mime": "application/zip"}
    if data.startswith(b"\x02#!SILK_V3") or data.startswith(b"#!SILK_V3"):
        return {"format": "silk", "extension": ".silk", "mime": "audio/silk"}
    if data.startswith(b"#!AMR"):
        return {"format": "amr", "extension": ".amr", "mime": "audio/amr"}
    if data.startswith(b"\x7fELF"):
        return {"format": "elf", "extension": "", "mime": "application/octet-stream"}
    if data.startswith(b"Rar!"):
        return {"format": "rar", "extension": ".rar", "mime": "application/vnd.rar"}
    if data.startswith(b"7z\xbc\xaf\x27\x1c"):
        return {"format": "7z", "extension": ".7z", "mime": "application/x-7z-compressed"}
    if data.startswith(b"\x1f\x8b"):
        return {"format": "gzip", "extension": ".gz", "mime": "application/gzip"}
    if data.startswith(b"{") or data.startswith(b"<") or data.startswith((b"<!DOCTYPE", b"<!doctype")):
        return {"format": "text", "extension": ".txt", "mime": "text/plain"}
    return {"format": "binary", "extension": "", "mime": "application/octet-stream"}


def safe_filename(name: str, fallback: str = "attachment") -> str:
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = "".join(c for c in name if ord(c) >= 32 and c not in "\x7f")
    name = name.strip(". ")
    if not name or name in (".", ".."):
        name = fallback
    return name[:180]


class MediaResolver:
    def __init__(self, client: NativeQueryClient | None = None):
        self.client = client or NativeQueryClient()

    def resolve(self, parsed: dict[str, Any], check_local: bool = True) -> dict[str, Any]:
        candidates = list(parsed.get("candidates") or [])
        base = {
            "msg_id": parsed.get("msg_id"),
            "kind": parsed.get("kind"),
            "candidate_count": len(candidates),
        }
        if not candidates:
            return {**base, "available_local": False, "reason": "no_local_path_mapping"}
        if not check_local:
            return {**base, "available_local": None, "candidates": candidates}
        paths = [str(c["relative_path"]) for c in candidates]
        found = self.client.media_find(paths)
        selected = found.get("relative_path", "")
        candidate = next((c for c in candidates if c["relative_path"] == selected), candidates[0])
        if not found.get("exists"):
            return {
                **base,
                "available_local": False,
                "reason": "metadata_exists_but_file_not_downloaded_or_cleaned",
                "candidate_count": len(candidates),
            }
        result = {
            **base,
            "available_local": True,
            "relative_path": selected,
            "name": candidate.get("name") or os.path.basename(selected),
            "role": candidate.get("role", "original"),
            "source_kind": candidate.get("kind", parsed.get("kind")),
            "size": int(found.get("size") or 0),
            "mtime": int(found.get("mtime") or 0),
        }
        result.update(sniff(str(found.get("magic_hex") or "")))
        return result

    def export(self, parsed: dict[str, Any]) -> dict[str, Any]:
        resolved = self.resolve(parsed, check_local=True)
        if not resolved.get("available_local"):
            return resolved
        name = resolved.get("name") or parsed.get("details", {}).get("filename") or "attachment"
        name = safe_filename(str(name), fallback=f"message-{resolved.get('msg_id', 'unknown')}")
        if resolved.get("format") == "silk" and name.lower().endswith(".amr"):
            name = name[:-4] + ".silk"
        elif resolved.get("extension") and not Path(name).suffix and resolved["extension"] != ".zip":
            name += resolved["extension"]
        output_name = f"{resolved.get('msg_id', 'unknown')}_{name}"
        copied = self.client.media_copy(resolved["relative_path"], output_name)
        if not copied.get("copied"):
            return {**resolved, "exported": False, "error": "safe_copy_failed"}
        export_path = Path(copied.get("export_path") or "")
        if not export_path.is_file():
            return {**resolved, "exported": False, "error": "copied_file_missing"}
        digest = hashlib.sha256()
        with open(export_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        actual_size = export_path.stat().st_size
        if actual_size != resolved.get("size"):
            return {**resolved, "exported": False, "error": "copy_size_mismatch", "expected": resolved.get("size"), "actual": actual_size}
        return {
            **resolved,
            "exported": True,
            "export_path": str(export_path),
            "size": actual_size,
            "sha256": digest.hexdigest(),
        }
