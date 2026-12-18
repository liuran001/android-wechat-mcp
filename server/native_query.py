#!/usr/bin/env python3
"""Client for the native, read-only Android message query helper."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


class NativeQueryClient:
    def __init__(self, query_dir: str | Path | None = None):
        default = Path("/sdcard/Download/DSH-Go/wechat-mcp/queries")
        self.query_dir = Path(query_dir or os.environ.get("WECHAT_QUERY_DIR", default))

    @staticmethod
    def _hex(value: str) -> str:
        return value.encode("utf-8").hex()

    def request(
        self,
        action: str = "search",
        *,
        msg_id: int = 0,
        session_id: str = "",
        query: str = "",
        kind: str = "all",
        start_ms: int = 0,
        end_ms: int = 0,
        limit: int = 50,
        offset: int = 0,
        order: str = "desc",
        relative_path: str = "",
        output_name: str = "",
        msg_ids: list[int] | None = None,
        timeout_seconds: int = 20,
    ) -> dict[str, Any]:
        if action not in ("get", "search", "media_stat", "media_copy", "media_find", "accounts"):
            raise ValueError("unsupported native query action")
        if action == "get" and int(msg_id) <= 0:
            raise ValueError("msg_id is required for get")
        self.query_dir.mkdir(parents=True, exist_ok=True)
        request_id = f"q{time.time_ns()}-{os.getpid()}.req"
        request_path = self.query_dir / request_id
        response_path = self.query_dir / f"{request_id}.json"
        lines = [
            f"action={action}",
            f"kind={kind}",
            f"msg_id={int(msg_id)}",
            f"start_ms={int(start_ms)}",
            f"end_ms={int(end_ms)}",
            f"limit={max(1, min(200, int(limit)))}",
            f"offset={max(0, int(offset))}",
            f"order={'asc' if order == 'asc' else 'desc'}",
            f"session_hex={self._hex(session_id)}",
            f"query_hex={self._hex(query)}",
            f"path_hex={self._hex(relative_path)}",
            f"name_hex={self._hex(output_name)}",
            "msg_ids=" + ",".join(str(int(x)) for x in (msg_ids or [])[:256]),
        ]
        tmp = self.query_dir / f".{request_id}.tmp"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, request_path)
        deadline = time.monotonic() + max(1, min(120, timeout_seconds))
        try:
            while time.monotonic() < deadline:
                if response_path.exists():
                    with open(response_path, "r", encoding="utf-8") as f:
                        result = json.load(f)
                    if result.get("error"):
                        raise RuntimeError(str(result["error"]))
                    return result
                time.sleep(0.15)
            raise TimeoutError("native query did not respond; the read-only watcher may be stopped")
        finally:
            # Only remove artifacts created for this request. A response that has
            # already been parsed is gone; a late response is never reused.
            try:
                response_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                request_path.unlink(missing_ok=True)
            except OSError:
                pass

    def get(self, msg_id: int, timeout_seconds: int = 20) -> dict[str, Any] | None:
        result = self.request("get", msg_id=msg_id, limit=1, timeout_seconds=timeout_seconds)
        messages = result.get("messages") or []
        return messages[0] if messages else None

    def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        result = self.request("search", **kwargs)
        return list(result.get("messages") or [])

    def media_stat(self, relative_path: str, timeout_seconds: int = 20) -> dict[str, Any]:
        return self.request("media_stat", relative_path=relative_path, timeout_seconds=timeout_seconds)

    def media_find(self, relative_paths: list[str], timeout_seconds: int = 60) -> dict[str, Any]:
        paths = [p for p in relative_paths if p and "\n" not in p]
        if not paths:
            raise ValueError("relative_paths is empty")
        return self.request("media_find", relative_path="\n".join(paths), timeout_seconds=timeout_seconds)

    def media_copy(self, relative_path: str, output_name: str, timeout_seconds: int = 30) -> dict[str, Any]:
        return self.request(
            "media_copy", relative_path=relative_path, output_name=output_name,
            timeout_seconds=timeout_seconds,
        )

    def accounts(self, timeout_seconds: int = 30) -> dict[str, Any]:
        """Ask the read-only native helper to refresh Android user/clone discovery."""
        return self.request("accounts", timeout_seconds=timeout_seconds)
