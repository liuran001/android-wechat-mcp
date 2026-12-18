#!/usr/bin/env python3
"""Backfill searchable text for historical merged-forward messages.

Uses the existing read-only native query helper; never copies or modifies the
original WeChat database. Run only against the local index.
"""
from __future__ import annotations

import sqlite3
import sys
import time
import os
from pathlib import Path

from build_index import ensure_search_schema, searchable_message_text
from native_query import NativeQueryClient

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("WECHAT_DATA_DIR", BASE_DIR / "data"))
DB_PATH = Path(os.environ.get("WECHAT_MCP_DB", DATA_DIR / "wechat_index.db"))


def main() -> int:
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.execute("PRAGMA busy_timeout=60000")
    ensure_search_schema(conn)
    conn.commit()
    targets = {
        int(row[0]) for row in conn.execute(
            "SELECT msg_id FROM messages WHERE type=49 AND content LIKE '[聊天记录]%'"
        )
    }
    print(f"forward_targets={len(targets)}", flush=True)
    native = NativeQueryClient()
    updated = 0
    seen: set[int] = set()
    ordered = sorted(targets)
    for start in range(0, len(ordered), 200):
        batch = ordered[start : start + 200]
        rows = native.search(
            kind="app", msg_ids=batch, limit=200, timeout_seconds=60,
        )
        for raw in rows:
            msg_id = int(raw.get("msg_id") or 0)
            if msg_id not in targets or msg_id in seen:
                continue
            text = searchable_message_text(raw.get("content", ""), 49, raw.get("trans_content", ""))
            conn.execute(
                "UPDATE messages SET search_text=CASE "
                "WHEN instr(?,content)=0 THEN content || char(10) || ? ELSE ? END "
                "WHERE msg_id=?",
                (text, text, text, msg_id),
            )
            seen.add(msg_id)
            updated += 1
        conn.commit()
        print(f"batch_start={start} rows={len(rows)} updated={updated}", flush=True)
        time.sleep(0.2)
    conn.close()
    print(f"done updated={updated} seen={len(seen)} targets={len(targets)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
