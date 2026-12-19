#!/usr/bin/env python3
"""Synthetic tests for account isolation and voice transcript indexing."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from accounts import AccountRegistry


class AccountRegistryTest(unittest.TestCase):
    def test_aliases_and_manifest_status(self) -> None:
        with tempfile.TemporaryDirectory() as root_text:
            root = Path(root_text)
            config = root / "accounts.json"
            config.write_text(json.dumps({"accounts": [
                {"id": "default", "user_id": 0, "account_hash": "mainhash", "db_path": str(root / "main.db"), "aliases": ["main"], "nickname": "合成主号", "wechat_id": "main_wechat_id"},
                {"id": "u999-abc", "user_id": 999, "account_hash": "abc", "db_path": str(root / "clone.db"), "aliases": ["clone"]},
            ]}), encoding="utf-8")
            with patch("accounts.os.environ.get", side_effect=lambda key, default=None: str(config) if key == "WECHAT_ACCOUNTS_CONFIG" else default):
                registry = AccountRegistry(root / "main.db")
            self.assertEqual(registry.get("clone").account_id, "u999-abc")
            discovery = {"accounts": [
                {"account_id": "u0-mainhash", "user_id": 0, "account_hash_prefix": "mainhash", "openable": True, "source_present": True, "nickname": "合成主号", "wechat_id": "main_wechat_id", "wxid": "wxid_main"},
                {"account_id": "u999-abc", "user_id": 999, "account_hash_prefix": "abc", "openable": True, "source_present": True, "nickname": "合成分身", "wechat_id": "clone_wechat_id", "wxid": "wxid_clone"},
                {"account_id": "u999-other", "user_id": 999, "account_hash_prefix": "other", "openable": False, "source_present": True},
            ]}
            status = registry.status(discovery)
            self.assertEqual(len(status), 3)
            main = next(row for row in status if row["account_id"] == "default")
            clone = next(row for row in status if row["account_id"] == "u999-abc")
            self.assertEqual(main["nickname"], "合成主号")
            self.assertEqual(main["wechat_id"], "main_wechat_id")
            self.assertEqual(clone["nickname"], "合成分身")
            self.assertEqual(clone["wxid"], "wxid_clone")
            self.assertFalse(next(row for row in status if row["account_hash"] == "other")["openable"])


class VoiceIndexTest(unittest.TestCase):
    def test_transcript_is_searchable(self) -> None:
        with tempfile.TemporaryDirectory() as root_text:
            db = Path(root_text) / "index.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE messages(
                    id INTEGER PRIMARY KEY,msg_id INTEGER,session_id TEXT,sender_id TEXT,
                    sender_name TEXT,create_time INTEGER,type INTEGER,type_name TEXT,
                    content TEXT,search_text TEXT,is_send INTEGER,msg_svr_id INTEGER,img_path TEXT
                );
                CREATE VIRTUAL TABLE messages_fts USING fts5(
                    search_text,content='messages',content_rowid='id',tokenize='trigram'
                );
                INSERT INTO messages VALUES(1,1,'chat','u','u',1797600000000,34,'语音','[语音]','[语音]',0,0,'');
                """
            )
            conn.execute("INSERT INTO meta VALUES('schema_version','2')")
            conn.execute("INSERT INTO meta VALUES('fts_tokenizer','trigram')")
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            conn.commit()
            conn.close()
            needle = "合成转写检索短语"
            with patch.object(server, "_db_path", return_value=db):
                server._record_voice_transcript("default", 1, "zh", needle, "sha")
            conn = sqlite3.connect(db)
            hit = conn.execute(
                "SELECT m.msg_id FROM messages_fts f JOIN messages m ON m.id=f.rowid "
                "WHERE messages_fts MATCH ?", (f'"{needle}"',)
            ).fetchall()
            self.assertEqual(hit, [(1,)])
            conn.close()


if __name__ == "__main__":
    unittest.main()
