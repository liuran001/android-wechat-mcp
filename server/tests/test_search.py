#!/usr/bin/env python3
"""Synthetic tests for searchable rich text, migration, and voice transcripts."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from build_index import build, ensure_search_schema, searchable_message_text


class SearchIndexTest(unittest.TestCase):
    def test_forward_text_is_searchable(self) -> None:
        with tempfile.TemporaryDirectory() as root_text:
            root = Path(root_text)
            source = root / "source.db"
            out = root / "index.db"
            conn = sqlite3.connect(source)
            conn.executescript(
                """
                CREATE TABLE rcontact(username TEXT, alias TEXT, nickName TEXT, remark TEXT, type INTEGER);
                CREATE TABLE rconversation(username TEXT, unReadCount INTEGER, conversationTime INTEGER);
                CREATE TABLE message(
                    msgId INTEGER, talker TEXT, isSend INTEGER, createTime INTEGER,
                    type INTEGER, content TEXT, imgPath TEXT, msgSvrId INTEGER, transContent TEXT
                );
                """
            )
            needle = "只存在于合并转发正文的唯一短语"
            xml = (
                "<msg><appmsg><title>合并记录</title><type>19</type><recorditem>"
                "<recordinfo><datalist><dataitem datatype=\"1\">"
                f"<datadesc>{needle}</datadesc>"
                "</dataitem></datalist></recordinfo></recorditem></appmsg></msg>"
            )
            conn.execute(
                "INSERT INTO message VALUES(1,'chat',0,1797600000000,49,?,'',0,'')",
                (xml,),
            )
            conn.commit()
            conn.close()
            build(source, out)
            index = sqlite3.connect(out)
            self.assertEqual(index.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "2")
            hit = index.execute(
                "SELECT m.msg_id FROM messages_fts f JOIN messages m ON m.id=f.rowid "
                "WHERE messages_fts MATCH ?", (f'"{needle}"',)
            ).fetchall()
            self.assertEqual(hit, [(1,)])
            self.assertIn(needle, index.execute("SELECT search_text FROM messages").fetchone()[0])
            index.close()

    def test_voice_transcript_updates_fts(self) -> None:
        with tempfile.TemporaryDirectory() as root_text:
            root = Path(root_text)
            db = root / "index.db"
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
            conn.commit()
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            ensure_search_schema(conn)
            needle = "合成语音转写唯一短语"
            conn.execute(
                "INSERT INTO voice_transcripts(msg_id,language,text,audio_sha256,updated_at) "
                "VALUES(1,'zh',?,'sha','now')", (needle,)
            )
            conn.execute(
                "UPDATE messages SET search_text=COALESCE(search_text,content) || char(10) || ? WHERE msg_id=1",
                (needle,),
            )
            conn.commit()
            hit = conn.execute(
                "SELECT m.msg_id FROM messages_fts f JOIN messages m ON m.id=f.rowid "
                "WHERE messages_fts MATCH ?", (f'"{needle}"',)
            ).fetchall()
            self.assertEqual(hit, [(1,)])
            conn.close()

    def test_searchable_text_keeps_summary_and_plain_text(self) -> None:
        xml = '<msg><appmsg><title>标题</title><type>5</type><des>说明</des></appmsg></msg>'
        text = searchable_message_text(xml, 49)
        self.assertIn("标题", text)
        self.assertIn("说明", text)


if __name__ == "__main__":
    unittest.main()
