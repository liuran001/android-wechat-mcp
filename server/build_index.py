#!/usr/bin/env python3
"""Build a compact, read-only index for the phone WeChat MCP.

Source: a decrypted SQLite copy of Android WeChat's EnMicroMsg.db.
Output: data/wechat_index.db, containing messages, sessions, contacts,
group members, and (when available) an FTS5 trigram index.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterable

try:
    import zstandard as zstd
except Exception:  # pragma: no cover
    zstd = None


TYPE_NAMES = {
    1: "文本",
    3: "图片",
    34: "语音",
    37: "好友验证",
    42: "名片",
    43: "视频",
    47: "表情",
    48: "位置",
    49: "应用消息",
    50: "通话",
    51: "视频号",
    62: "小视频",
    10000: "系统消息",
    10002: "系统消息",
}

APP_TYPES = {
    5: "链接",
    6: "文件",
    19: "聊天记录",
    33: "小程序",
    36: "小程序",
    51: "视频号",
    52: "视频号",
    53: "视频号",
    54: "视频号",
    55: "视频号",
    56: "视频号",
    57: "引用",
    2000: "转账",
    2001: "红包",
    2003: "礼物",
}


def qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({qident(table)})")}


def ensure_fts_triggers(conn: sqlite3.Connection) -> bool:
    """Keep the external-content FTS table in sync during incremental imports."""
    if not table_exists(conn, "messages_fts"):
        return False
    conn.executescript(
        """
        CREATE TRIGGER IF NOT EXISTS messages_live_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid,search_text) VALUES(new.id,new.search_text);
        END;
        CREATE TRIGGER IF NOT EXISTS messages_live_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts,rowid,search_text)
            VALUES('delete',old.id,old.search_text);
        END;
        CREATE TRIGGER IF NOT EXISTS messages_live_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts,rowid,search_text)
            VALUES('delete',old.id,old.search_text);
            INSERT INTO messages_fts(rowid,search_text) VALUES(new.id,new.search_text);
        END;
        """
    )
    return True


def ensure_search_schema(conn: sqlite3.Connection) -> None:
    """Migrate an existing index while retaining its previous summary search."""
    if not table_exists(conn, "messages"):
        return
    if "search_text" not in table_columns(conn, "messages"):
        conn.execute("ALTER TABLE messages ADD COLUMN search_text TEXT")
        conn.execute("UPDATE messages SET search_text=content WHERE search_text IS NULL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS voice_transcripts("
        "msg_id INTEGER NOT NULL,language TEXT NOT NULL,text TEXT NOT NULL,"
        "audio_sha256 TEXT,updated_at TEXT,PRIMARY KEY(msg_id,language))"
    )
    if table_exists(conn, "messages_fts") and "search_text" not in table_columns(conn, "messages_fts"):
        conn.executescript(
            "DROP TRIGGER IF EXISTS messages_live_ai;"
            "DROP TRIGGER IF EXISTS messages_live_ad;"
            "DROP TRIGGER IF EXISTS messages_live_au;"
            "DROP TABLE messages_fts;"
        )
        tokenizer = "trigram"
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='fts_tokenizer'").fetchone()
            if row and row[0] in ("trigram", "unicode61"):
                tokenizer = row[0]
        except sqlite3.Error:
            pass
        conn.execute(
            "CREATE VIRTUAL TABLE messages_fts USING fts5("
            f"search_text,content='messages',content_rowid='id',tokenize='{tokenizer}')"
        )
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    ensure_fts_triggers(conn)
    conn.execute(
        "INSERT INTO meta(key,value) VALUES('schema_version','2') "
        "ON CONFLICT(key) DO UPDATE SET value='2'"
    )


def first_present(cols: set[str], *names: str) -> str | None:
    for name in names:
        if name in cols:
            return name
    return None


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def decompress_bytes(raw: bytes) -> bytes:
    """WCDB may store zstd-compressed message content as BLOB."""
    if zstd is not None:
        for candidate in (raw, raw[4:] if len(raw) > 4 else b""):
            if not candidate:
                continue
            try:
                return zstd.ZstdDecompressor().decompress(candidate, max_output_size=64 * 1024 * 1024)
            except Exception:
                pass
    return raw


def to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = decompress_bytes(value)
        return value.decode("utf-8", "replace")
    if isinstance(value, memoryview):
        return to_text(bytes(value))
    return str(value)


def parse_app_message(text: str) -> str:
    """Turn an Android WeChat appmsg XML into a short readable line."""
    title = descr = app_type = ""
    try:
        # Some rows have a leading sender prefix already stripped by the caller.
        start = text.find("<msg")
        if start > 0:
            text = text[start:]
        root = ET.fromstring(text)
        appmsg = root.find(".//appmsg")
        if appmsg is None:
            appmsg = root
        title = (appmsg.findtext("title") or "").strip()
        descr = (appmsg.findtext("descr") or appmsg.findtext("des") or "").strip()
        app_type = (appmsg.findtext("type") or "").strip()
    except Exception:
        title = re.search(r"<title>(.*?)</title>", text, re.S)
        descr = re.search(r"<des(?:cr)?>(.*?)</des(?:cr)?>", text, re.S)
        app_type = re.search(r"<type>(.*?)</type>", text, re.S)
        title = title.group(1).strip() if title else ""
        descr = descr.group(1).strip() if descr else ""
        app_type = app_type.group(1).strip() if app_type else ""
    label = APP_TYPES.get(int(app_type), "应用消息") if app_type.isdigit() else "应用消息"
    parts = [f"[{label}]"]
    if title:
        parts.append(title)
    if descr and descr not in (title,):
        parts.append(descr)
    return " ".join(parts)[:2000]


def parse_content(raw: Any, msg_type: int) -> str:
    text = to_text(raw)
    if not text:
        return ""
    if msg_type == 1:
        return text
    if msg_type == 49:
        return parse_app_message(text)
    if msg_type in (3, 34, 43, 47, 50, 42, 48, 51, 62):
        return f"[{TYPE_NAMES.get(msg_type, '消息')}]"
    if msg_type in (10000, 10002):
        return text
    if text.lstrip().startswith("<msg"):
        return parse_app_message(text)
    return text


def searchable_message_text(raw: Any, msg_type: int, trans_content: Any = "") -> str:
    """Build bounded plain searchable text without changing the display summary."""
    text = to_text(raw)
    transcript = to_text(trans_content).strip()
    parts = [parse_content(text, msg_type)]
    if transcript:
        parts.append(transcript)
    start = text.find("<msg")
    if start >= 0:
        try:
            root = ET.fromstring(text[start:])
            for element in root.iter():
                if element.text and element.text.strip():
                    parts.append(element.text.strip())
                for key, value in element.attrib.items():
                    if key.lower() in {
                        "label", "poiname", "nickname", "username", "alias", "province", "city",
                        "sign", "title", "content", "desc", "description", "fromusername", "displayname",
                    } and value.strip():
                        parts.append(value.strip())
        except ET.ParseError:
            pass
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        normalized = re.sub(r"\s+", " ", str(part)).strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return "\n".join(out)[:50_000]


def split_group_sender(text: str) -> tuple[str | None, str]:
    """Android group messages usually begin with 'wxid_xxx:\\n'."""
    if "\n" not in text:
        return None, text
    first, rest = text.split("\n", 1)
    if len(first) <= 80 and first.endswith(":"):
        candidate = first[:-1].strip()
        if candidate and not any(ch.isspace() for ch in candidate):
            return candidate, rest
    return None, text


def extract_group_prefix(text: str, msg_type: int) -> tuple[str | None, str]:
    """Extract a group sender prefix while preserving the message body."""
    if not text:
        return None, text
    first, sep, rest = text.partition("\n")
    if msg_type in (1, 3, 49):
        if sep and first.endswith(":") and len(first) <= 80:
            candidate = first[:-1].strip()
            if candidate and not any(ch.isspace() for ch in candidate):
                return candidate, rest
    if msg_type in (34, 47):
        if ":" in first:
            candidate = first.split(":", 1)[0].strip()
            if candidate and len(candidate) <= 80 and not any(ch.isspace() for ch in candidate):
                return candidate, text
    return None, text


def load_contacts(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    if not table_exists(conn, "rcontact"):
        return {}, []
    cols = table_columns(conn, "rcontact")
    username_col = first_present(cols, "username")
    if not username_col:
        return {}, []
    alias_col = first_present(cols, "alias")
    nick_col = first_present(cols, "nickName", "nickname")
    remark_col = first_present(cols, "remark", "conRemark")
    type_col = first_present(cols, "type")
    select = [username_col]
    for c in (alias_col, nick_col, remark_col, type_col):
        select.append(c if c else "NULL")
    rows = conn.execute(
        "SELECT " + ",".join(qident(c) if c != "NULL" else "NULL" for c in select) + " FROM rcontact"
    )
    contacts: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        username = to_text(row[0])
        if not username:
            continue
        alias = to_text(row[1])
        nickname = to_text(row[2])
        remark = to_text(row[3])
        try:
            ctype = int(row[4] or 0)
        except Exception:
            ctype = 0
        display = remark or nickname or alias or username
        item = {
            "username": username,
            "display_name": display,
            "nickname": nickname,
            "remark": remark,
            "alias": alias,
            "type": ctype,
        }
        contacts[username] = item
        out.append(item)
    return contacts, out


def load_conversations(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    if not table_exists(conn, "rconversation"):
        return {}
    cols = table_columns(conn, "rconversation")
    username_col = first_present(cols, "username")
    if not username_col:
        return {}
    unread_col = first_present(cols, "unReadCount", "unreadCount", "unread")
    time_col = first_present(cols, "conversationTime", "lastTime", "last_time")
    chat_type_col = first_present(cols, "chatType", "chat_type")
    select = [username_col, unread_col, time_col, chat_type_col]
    rows = conn.execute(
        "SELECT " + ",".join(qident(c) if c else "NULL" for c in select) + " FROM rconversation"
    )
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        username = to_text(row[0])
        if not username:
            continue
        try:
            unread = int(row[1] or 0)
        except Exception:
            unread = 0
        try:
            last_time = int(row[2] or 0)
        except Exception:
            last_time = 0
        out[username] = {
            "display_name": "",
            "chat_type": int(row[3] or 0) if row[3] is not None else 0,
            "unread": unread,
            "conversation_time": last_time,
        }
    return out


def load_chatrooms(conn: sqlite3.Connection, contacts: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Read group member lists and display names when a chatroom table exists."""
    candidates = []
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE '%chatroom%'"
    ):
        cols = table_columns(conn, name)
        if first_present(cols, "chatroomname", "chatroom_name", "username") and first_present(
            cols, "memberlist", "member_list", "members"
        ):
            candidates.append(name)
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    for table in candidates:
        cols = table_columns(conn, table)
        id_col = first_present(cols, "chatroomname", "chatroom_name", "username")
        mem_col = first_present(cols, "memberlist", "member_list", "members")
        name_col = first_present(cols, "chatroomnick", "chatroomNick", "displayname")
        if not id_col or not mem_col:
            continue
        select_cols = [id_col, mem_col, name_col or "NULL"]
        for room, members, room_name in conn.execute(
            f"SELECT {qident(select_cols[0])}, {qident(select_cols[1])}, "
            + (qident(select_cols[2]) if select_cols[2] != "NULL" else "NULL")
            + f" FROM {qident(table)}"
        ):
            room_id = to_text(room)
            raw = to_text(members)
            if not room_id:
                continue
            if room_name:
                names[room_id] = to_text(room_name)
            if not raw:
                continue
            for member in re.split(r"[;,\n\r|]+", raw):
                member = member.strip()
                if not member or len(member) > 128:
                    continue
                # Some versions prefix the owner/role, e.g. 'roomowner\\wxid_x'.
                if "\\" in member:
                    member = member.split("\\")[-1]
                if not member:
                    continue
                info = contacts.get(member)
                out.append(
                    {
                        "chatroom_id": room_id,
                        "member_id": member,
                        "display_name": info["display_name"] if info else member,
                        "source": "chatroom_table",
                    }
                )
    return out, names


def iter_source_messages(conn: sqlite3.Connection) -> Iterable[sqlite3.Row]:
    cols = table_columns(conn, "message")
    required = ["talker", "createTime", "type"]
    for name in required:
        if name not in cols:
            raise RuntimeError(f"message table missing column: {name}")
    msg_id_col = first_present(cols, "msgId", "msg_id")
    send_col = first_present(cols, "isSend", "is_send")
    content_col = first_present(cols, "content")
    img_col = first_present(cols, "imgPath", "img_path")
    svr_col = first_present(cols, "msgSvrId", "msg_svr_id")
    trans_col = first_present(cols, "transContent", "trans_content")
    select = [
        "rowid",
        msg_id_col or "NULL",
        "talker",
        send_col or "0",
        "createTime",
        "type",
        content_col or "''",
        img_col or "''",
        svr_col or "0",
        trans_col or "''",
    ]
    sql = "SELECT " + ",".join(qident(c) if c != "NULL" and c != "''" and c != "0" else c for c in select) + " FROM message"
    conn.row_factory = sqlite3.Row
    yield from conn.execute(sql)


def build(source: Path, out: Path, limit: int | None = None, no_fts: bool = False) -> None:
    if not source.exists():
        raise SystemExit(f"source database not found: {source}")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    src.execute("PRAGMA cache_size=-100000")
    contacts, contact_rows = load_contacts(src)
    conversations = load_conversations(src)
    chatroom_rows, chatroom_names = load_chatrooms(src, contacts)
    print(
        f"contacts={len(contact_rows)} conversations={len(conversations)} "
        f"chatroom_members={len(chatroom_rows)}",
        flush=True,
    )

    idx = sqlite3.connect(tmp)
    idx.execute("PRAGMA journal_mode=OFF")
    idx.execute("PRAGMA synchronous=OFF")
    idx.execute("PRAGMA temp_store=MEMORY")
    idx.execute("PRAGMA cache_size=-200000")
    idx.executescript(
        """
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE contacts(
            username TEXT PRIMARY KEY,
            display_name TEXT,
            nickname TEXT,
            remark TEXT,
            alias TEXT,
            type INTEGER
        );
        CREATE TABLE sessions(
            session_id TEXT PRIMARY KEY,
            display_name TEXT,
            is_group INTEGER,
            message_count INTEGER,
            last_time INTEGER,
            last_message TEXT,
            last_type INTEGER,
            last_sender_name TEXT,
            unread INTEGER
        );
        CREATE TABLE messages(
            id INTEGER PRIMARY KEY,
            msg_id INTEGER,
            session_id TEXT NOT NULL,
            sender_id TEXT,
            sender_name TEXT,
            create_time INTEGER NOT NULL,
            type INTEGER,
            type_name TEXT,
            content TEXT,
            search_text TEXT,
            is_send INTEGER,
            msg_svr_id INTEGER,
            img_path TEXT
        );
        CREATE INDEX idx_messages_session_time ON messages(session_id, create_time);
        CREATE INDEX idx_messages_time ON messages(create_time);
        CREATE INDEX idx_messages_session_sender ON messages(session_id, sender_id);
        CREATE TABLE chatroom_members(
            chatroom_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            display_name TEXT,
            source TEXT,
            PRIMARY KEY(chatroom_id, member_id)
        );
        CREATE TABLE voice_transcripts(
            msg_id INTEGER NOT NULL,
            language TEXT NOT NULL,
            text TEXT NOT NULL,
            audio_sha256 TEXT,
            updated_at TEXT,
            PRIMARY KEY(msg_id, language)
        );
        """
    )
    idx.executemany(
        "INSERT INTO contacts(username,display_name,nickname,remark,alias,type) VALUES(?,?,?,?,?,?)",
        [
            (
                c["username"],
                c["display_name"],
                c["nickname"],
                c["remark"],
                c["alias"],
                c["type"],
            )
            for c in contact_rows
        ],
    )
    if chatroom_rows:
        idx.executemany(
            "INSERT OR IGNORE INTO chatroom_members(chatroom_id,member_id,display_name,source) VALUES(?,?,?,?)",
            [
                (r["chatroom_id"], r["member_id"], r["display_name"], r["source"])
                for r in chatroom_rows
            ],
        )

    stats: dict[str, dict[str, Any]] = {}
    batch: list[tuple[Any, ...]] = []
    count = 0
    started = time.time()
    for row in iter_source_messages(src):
        if limit is not None and count >= limit:
            break
        rid = int(row[0])
        msg_id = int(row[1] or 0) if row[1] is not None else 0
        talker = to_text(row[2])
        if not talker:
            continue
        is_send = int(row[3] or 0)
        create_time = int(row[4] or 0)
        msg_type = int(row[5] or 0) & 0xFFFF
        raw_content = row[6]
        img_path = to_text(row[7])
        msg_svr_id = int(row[8] or 0) if row[8] is not None else 0
        trans_content = row[9] if len(row) > 9 else ""
        is_group = talker.endswith("@chatroom")
        raw_text = to_text(raw_content)
        sender_id = ""
        sender_name = ""
        if is_send:
            sender_id = "me"
            sender_name = "我"
            text = parse_content(raw_text, msg_type)
        elif is_group:
            parsed, raw_text = extract_group_prefix(raw_text, msg_type)
            if parsed:
                sender_id = parsed
            text = parse_content(raw_text, msg_type)
            sender_name = contacts.get(sender_id, {}).get("display_name", sender_id or "群成员")
        else:
            sender_id = talker
            text = parse_content(raw_text, msg_type)
            sender_name = contacts.get(talker, {}).get("display_name", talker)
        type_name = TYPE_NAMES.get(msg_type, f"消息类型{msg_type}")
        search_text = searchable_message_text(raw_content, msg_type, trans_content)
        batch.append(
            (
                rid,
                msg_id,
                talker,
                sender_id,
                sender_name,
                create_time,
                msg_type,
                type_name,
                text,
                search_text,
                is_send,
                msg_svr_id,
                img_path,
            )
        )
        st = stats.setdefault(
            talker,
            {
                "count": 0,
                "last_time": 0,
                "last_message": "",
                "last_type": 0,
                "last_sender_name": "",
            },
        )
        st["count"] += 1
        if create_time >= st["last_time"]:
            st["last_time"] = create_time
            st["last_message"] = text[:200].replace("\n", " ")
            st["last_type"] = msg_type
            st["last_sender_name"] = sender_name
        count += 1
        if len(batch) >= 2000:
            idx.executemany(
                "INSERT OR REPLACE INTO messages(id,msg_id,session_id,sender_id,sender_name,"
                "create_time,type,type_name,content,search_text,is_send,msg_svr_id,img_path) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                batch,
            )
            batch.clear()
            idx.commit()
            if count % 100000 == 0:
                elapsed = time.time() - started
                print(f"messages={count} rate={count/max(elapsed,0.1):.0f}/s", flush=True)
    if batch:
        idx.executemany(
            "INSERT OR REPLACE INTO messages(id,msg_id,session_id,sender_id,sender_name,"
            "create_time,type,type_name,content,search_text,is_send,msg_svr_id,img_path) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            batch,
        )
        batch.clear()
    idx.commit()
    print(f"messages inserted={count}", flush=True)

    # Sessions from conversations plus any talker seen only in messages.
    session_ids = set(conversations) | set(stats)
    session_rows = []
    for sid in session_ids:
        conv = conversations.get(sid, {})
        st = stats.get(sid, {})
        display = contacts.get(sid, {}).get("display_name", "")
        if not display:
            display = chatroom_names.get(sid, "")
        if not display:
            display = conv.get("display_name") or ""
        if not display:
            display = sid
        is_group = 1 if sid.endswith("@chatroom") else 0
        last_time = st.get("last_time") or conv.get("conversation_time") or 0
        session_rows.append(
            (
                sid,
                display,
                is_group,
                st.get("count", 0),
                last_time,
                st.get("last_message", ""),
                st.get("last_type", 0),
                st.get("last_sender_name", ""),
                conv.get("unread", 0),
            )
        )
    idx.executemany(
        "INSERT INTO sessions(session_id,display_name,is_group,message_count,last_time,"
        "last_message,last_type,last_sender_name,unread) VALUES(?,?,?,?,?,?,?,?,?)",
        session_rows,
    )
    idx.commit()
    fts_tokenizer = "none"
    if not no_fts:
        try:
            idx.execute(
                "CREATE VIRTUAL TABLE messages_fts USING fts5("
                "search_text, content='messages', content_rowid='id', tokenize='trigram')"
            )
            idx.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            idx.commit()
            fts_tokenizer = "trigram"
            print("FTS5 trigram index built", flush=True)
        except Exception as exc:
            print(f"FTS5 trigram failed: {exc}; falling back to unicode61", flush=True)
            try:
                idx.execute(
                    "CREATE VIRTUAL TABLE messages_fts USING fts5("
                    "search_text, content='messages', content_rowid='id', tokenize='unicode61')"
                )
                idx.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
                idx.commit()
                fts_tokenizer = "unicode61"
                print("FTS5 unicode61 index built", flush=True)
            except Exception as exc2:
                print(f"FTS5 unavailable: {exc2}", flush=True)
                fts_tokenizer = "none"

    idx.executemany(
        "INSERT INTO meta(key,value) VALUES(?,?)",
        [
            ("schema_version", "2"),
            ("built_at", now_iso()),
            ("source_path", str(source)),
            ("source_size", str(source.stat().st_size)),
            ("message_count", str(count)),
            ("session_count", str(len(session_rows))),
            ("contact_count", str(len(contact_rows))),
            ("chatroom_member_count", str(len(chatroom_rows))),
            ("fts_tokenizer", fts_tokenizer),
            ("live_cursor", str(idx.execute("SELECT COALESCE(MAX(msg_id),0) FROM messages").fetchone()[0])),
        ],
    )
    ensure_fts_triggers(idx)
    idx.commit()
    idx.execute("ANALYZE")
    idx.commit()
    idx.close()
    src.close()
    os.replace(tmp, out)
    print(f"index written: {out} ({out.stat().st_size} bytes)", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="decrypted EnMicroMsg.db")
    ap.add_argument("--out", default=str(Path(__file__).parent / "data" / "wechat_index.db"))
    ap.add_argument("--limit", type=int, default=None, help="limit messages (for testing)")
    ap.add_argument("--no-fts", action="store_true")
    args = ap.parse_args()
    build(Path(args.source), Path(args.out), args.limit, args.no_fts)


if __name__ == "__main__":
    main()
