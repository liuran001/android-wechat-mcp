#!/usr/bin/env python3
"""Synthetic regression tests for incremental MCP index updates."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from build_index import ensure_fts_triggers
from live_sync import LiveSync


class LiveSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.db = root / "index.db"
        self.live = root / "live"
        self.live.mkdir()
        conn = sqlite3.connect(self.db)
        conn.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE contacts(
                username TEXT PRIMARY KEY,display_name TEXT,nickname TEXT,
                remark TEXT,alias TEXT,type INTEGER
            );
            CREATE TABLE sessions(
                session_id TEXT PRIMARY KEY,display_name TEXT,is_group INTEGER,
                message_count INTEGER,last_time INTEGER,last_message TEXT,
                last_type INTEGER,last_sender_name TEXT,unread INTEGER
            );
            CREATE TABLE messages(
                id INTEGER PRIMARY KEY,msg_id INTEGER,session_id TEXT NOT NULL,
                sender_id TEXT,sender_name TEXT,create_time INTEGER NOT NULL,
                type INTEGER,type_name TEXT,content TEXT,is_send INTEGER,
                msg_svr_id INTEGER,img_path TEXT
            );
            CREATE INDEX idx_messages_session_time ON messages(session_id,create_time);
            CREATE INDEX idx_messages_time ON messages(create_time);
            CREATE INDEX idx_messages_session_sender ON messages(session_id,sender_id);
            CREATE TABLE chatroom_members(
                chatroom_id TEXT,member_id TEXT,display_name TEXT,source TEXT,
                PRIMARY KEY(chatroom_id,member_id)
            );
            CREATE VIRTUAL TABLE messages_fts USING fts5(
                content,content='messages',content_rowid='id',tokenize='trigram'
            );
            """
        )
        conn.execute("INSERT INTO meta VALUES('live_cursor','0')")
        conn.execute(
            "INSERT INTO contacts VALUES('123@chatroom','示例群','','','',0)"
        )
        conn.commit()
        conn.close()
        self.sync = LiveSync(self.db)
        self.sync.live_dir = self.live
        self.sync.live_file = self.live / "pending.json"
        self.sync.trigger_file = self.live / "trigger"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def publish(self, messages: list[dict], cursor: int, generated: int) -> None:
        batch = {
            "schema": 1,
            "generated_at_ms": generated,
            "cursor_after": cursor,
            "source_max_msgid": cursor,
            "messages": messages,
            "conversations": [],
        }
        tmp = self.sync.live_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(batch), encoding="utf-8")
        os.replace(tmp, self.sync.live_file)

    def message(self, content: str, msg_id: int = 100, rowid: int = 7) -> dict:
        return {
            "id": rowid,
            "msg_id": msg_id,
            "session_id": "123@chatroom",
            "is_send": 0,
            "create_time": 1797600000000,
            "type": 1,
            "content": f"测试成员:\n{content}",
            "img_path": "",
            "msg_svr_id": 0,
        }

    def test_insert_ack_and_fts(self) -> None:
        self.publish([self.message("增量索引测试")], 100, 1000)
        result = self.sync.import_latest()
        self.assertTrue(result["ok"])
        self.assertEqual(result["inserted"], 1)
        self.assertFalse(self.sync.live_file.exists())
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT count(*) FROM messages_fts").fetchone()[0], 1)
        rows = conn.execute(
            "SELECT m.id FROM messages_fts f JOIN messages m ON m.id=f.rowid "
            "WHERE messages_fts MATCH ?", ('"增量索引测试"',)
        ).fetchall()
        self.assertEqual(rows, [(7,)])
        self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='live_cursor'").fetchone()[0], "100")
        conn.close()

    def test_update_ack_and_fts(self) -> None:
        self.publish([self.message("旧内容")], 100, 1000)
        self.sync.import_latest()
        self.publish([self.message("更新后的内容")], 100, 2000)
        result = self.sync.import_latest()
        self.assertTrue(result["ok"])
        self.assertEqual(result["updated"], 1)
        self.assertFalse(self.sync.live_file.exists())
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT content FROM messages WHERE id=7").fetchone()[0], "更新后的内容")
        self.assertEqual(conn.execute("SELECT count(*) FROM messages_fts").fetchone()[0], 1)
        conn.close()

    def test_empty_heartbeat_is_acknowledged(self) -> None:
        self.publish([], 100, 1000)
        result = self.sync.import_latest()
        self.assertTrue(result["ok"])
        self.assertEqual(result["imported"], 0)
        self.assertFalse(self.sync.live_file.exists())

    def test_recovered_duplicate_is_acknowledged(self) -> None:
        self.publish([self.message("重复恢复")], 100, 1000)
        self.sync.import_latest()
        self.publish([self.message("重复恢复")], 100, 1000)
        result = self.sync.import_latest()
        self.assertTrue(result.get("skipped"))
        self.assertFalse(self.sync.live_file.exists())

    def test_refresh_timeout_without_watcher(self) -> None:
        result = self.sync.refresh(1)
        self.assertEqual(result["refresh"], "timeout")
        self.assertTrue(self.sync.trigger_file.exists())

    def test_concurrent_imports_are_serialized(self) -> None:
        active = 0
        maximum = 0
        guard = threading.Lock()

        def wrapped(force=False):
            nonlocal active, maximum
            with guard:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.05)
            with guard:
                active -= 1
            return {"ok": True}

        with patch.object(self.sync, "_import_latest", side_effect=wrapped):
            threads = [threading.Thread(target=self.sync.import_latest) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(maximum, 1)

    def test_status_reports_stale_heartbeat(self) -> None:
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO meta VALUES('live_batch_generated_at_ms','1000')")
        conn.commit()
        conn.close()
        self.assertEqual(self.sync.status()["watcher_status"], "stale")


if __name__ == "__main__":
    unittest.main()
