#!/usr/bin/env python3
"""Read-only MCP server for the local phone WeChat chat index.

The server never talks to WeChat and never sends messages. It only reads
data/wechat_index.db, which is built from a decrypted snapshot.
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import os
import re
import shutil
import sqlite3
import sys
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from live_sync import LiveSync
from native_query import NativeQueryClient
from media_resolver import MediaResolver
from message_parser import parse_message
from document_reader import read_document
from voice_transcribe import VoiceTranscriber
from accounts import AccountRegistry, NotInitializedError, SHARED_DIR
from build_index import ensure_search_schema

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("WECHAT_DATA_DIR", BASE_DIR / "data"))
DB_PATH = Path(os.environ.get("WECHAT_MCP_DB", DATA_DIR / "wechat_index.db"))
LOCAL_TZ = dt.datetime.now().astimezone().tzinfo
LIVE = LiveSync(DB_PATH)
NATIVE = NativeQueryClient()
MEDIA = MediaResolver(NATIVE)
VOICE = VoiceTranscriber(MEDIA)
REGISTRY = AccountRegistry(DB_PATH)
AUTO_IMPORT_SECONDS = float(os.environ.get("WECHAT_AUTO_IMPORT_SECONDS", "2"))

mcp = MCPServer(
    "wechat",
    instructions=(
        "本机手机微信聊天记录的只读 MCP。先用 get_status 查看数据时间，再用 list_chats 找会话 ID，"
        "然后用 search_messages 或 get_chat_history 读取。对微信数据只读，不能发送消息；"
        "transcribe_voice 仅在本机解码和转写，不上传音频。"
    ),
)


def _context(account: str = ""):
    return REGISTRY.get(account, require_initialized=True)


def _db_path(account: str = "") -> Path:
    context = _context(account)
    return DB_PATH if context.account_id == "default" else context.db_path


def _live(account: str = "") -> LiveSync:
    return LIVE if _context(account).account_id == "default" else _context(account).live


def _native(account: str = "") -> NativeQueryClient:
    return NATIVE if _context(account).account_id == "default" else _context(account).native


def _media(account: str = "") -> MediaResolver:
    return MEDIA if _context(account).account_id == "default" else _context(account).media


def _voice(account: str = "") -> VoiceTranscriber:
    return VOICE if _context(account).account_id == "default" else _context(account).voice


def _connect(account: str = "") -> sqlite3.Connection:
    db_path = _db_path(account)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _error(message: str, **extra: Any) -> str:
    data: dict[str, Any] = {"error": message}
    data.update(extra)
    return _json(data)


def _not_initialized(context) -> str:
    return _json({
        "error": "wechat_mcp_not_initialized",
        "initialized": False,
        "needs_initialization": True,
        "account_id": context.account_id,
        "db_path": str(context.db_path),
        "agent_message": (
            "微信 MCP 尚未初始化。请告知用户需要先完成初始化；"
            "在 DSH-go 中调用 wechat_initialize，或按 docs/INSTALL.md 执行初始化。"
        ),
        "next_step": "Call wechat_initialize (DSH-go) or initialize_wechat (MCP), or follow docs/INSTALL.md.",
        "docs": "docs/INSTALL.md",
    })


def _safe_tool(func):
    """Turn an unknown account selection into a normal JSON tool error."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except NotInitializedError as exc:
            return _not_initialized(exc.context)
        except ValueError as exc:
            if str(exc).startswith("unknown_wechat_account:"):
                return _error(f"未知微信账号：{kwargs.get('account', '')}")
            raise
    return wrapper


def _clamp(value: int, default: int, low: int, high: int) -> int:
    try:
        value = int(value)
    except Exception:
        value = default
    return max(low, min(high, value))


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _meta(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM meta")}
    except sqlite3.Error:
        return {}


def _to_ms(value: Any) -> int:
    try:
        value = float(value)
    except Exception:
        return 0
    if abs(value) < 100_000_000_000:
        return int(value * 1000)
    return int(value)


def _time_str(ms: int) -> str:
    if not ms:
        return ""
    try:
        return dt.datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _parse_time(value: Any, end: bool = False) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return _to_ms(value)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return _to_ms(float(text))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = dt.date.fromisoformat(text)
        if end:
            moment = dt.datetime(day.year, day.month, day.day, 23, 59, 59, 999000, tzinfo=LOCAL_TZ)
        else:
            moment = dt.datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=LOCAL_TZ)
        return int(moment.timestamp() * 1000)
    text = text.replace("Z", "+00:00")
    moment = dt.datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=LOCAL_TZ)
    return int(moment.timestamp() * 1000)


def _time_where(start: Any, end: Any, column: str = "m.create_time") -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    start_ms = _parse_time(start, end=False)
    end_ms = _parse_time(end, end=True)
    if start_ms is not None:
        where.append(f"{column} >= ?")
        params.append(start_ms)
    if end_ms is not None:
        where.append(f"{column} <= ?")
        params.append(end_ms)
    return where, params


def _resolve_session(conn: sqlite3.Connection, chat: str) -> tuple[str | None, list[dict[str, Any]]]:
    chat = (chat or "").strip()
    if not chat:
        return None, []
    row = conn.execute(
        "SELECT session_id,display_name,is_group FROM sessions WHERE session_id=?",
        (chat,),
    ).fetchone()
    if row:
        return row["session_id"], []
    rows = conn.execute(
        "SELECT session_id,display_name,is_group FROM sessions "
        "WHERE display_name = ? COLLATE NOCASE ORDER BY last_time DESC LIMIT 10",
        (chat,),
    ).fetchall()
    if len(rows) == 1:
        return rows[0]["session_id"], []
    if len(rows) > 1:
        return None, [dict(r) for r in rows]
    # Contact aliases / usernames often resolve to a chat.
    contact = conn.execute(
        "SELECT username FROM contacts WHERE username=? OR alias=? OR nickname=? OR remark=? "
        "OR display_name=? COLLATE NOCASE LIMIT 1",
        (chat, chat, chat, chat, chat),
    ).fetchone()
    if contact:
        row = conn.execute(
            "SELECT session_id FROM sessions WHERE session_id=?", (contact["username"],)
        ).fetchone()
        if row:
            return row["session_id"], []
    like = f"%{_escape_like(chat)}%"
    rows = conn.execute(
        "SELECT session_id,display_name,is_group FROM sessions "
        "WHERE display_name LIKE ? ESCAPE '\\' OR session_id LIKE ? ESCAPE '\\' "
        "ORDER BY last_time DESC LIMIT 10",
        (like, like),
    ).fetchall()
    if len(rows) == 1:
        return rows[0]["session_id"], []
    return None, [dict(r) for r in rows]


def _resolve_contact(conn: sqlite3.Connection, name: str) -> tuple[str | None, list[dict[str, Any]]]:
    name = (name or "").strip()
    if not name:
        return None, []
    row = conn.execute("SELECT username FROM contacts WHERE username=?", (name,)).fetchone()
    if row:
        return row["username"], []
    rows = conn.execute(
        "SELECT username,display_name,nickname,alias,remark,type FROM contacts "
        "WHERE display_name=? COLLATE NOCASE OR nickname=? COLLATE NOCASE "
        "OR alias=? COLLATE NOCASE OR remark=? COLLATE NOCASE LIMIT 10",
        (name, name, name, name),
    ).fetchall()
    if len(rows) == 1:
        return rows[0]["username"], []
    if len(rows) > 1:
        return None, [dict(r) for r in rows]
    like = f"%{_escape_like(name)}%"
    rows = conn.execute(
        "SELECT username,display_name,nickname,alias,remark,type FROM contacts "
        "WHERE display_name LIKE ? ESCAPE '\\' OR nickname LIKE ? ESCAPE '\\' "
        "OR alias LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\' "
        "ORDER BY display_name LIMIT 10",
        (like, like, like, like),
    ).fetchall()
    if len(rows) == 1:
        return rows[0]["username"], []
    return None, [dict(r) for r in rows]


def _message_dict(row: sqlite3.Row, tokens: list[str] | None = None) -> dict[str, Any]:
    content = row["content"] or ""
    keys = set(row.keys())
    searchable = row["search_text"] if "search_text" in keys and row["search_text"] else content
    return {
        "id": row["id"],
        "msg_id": row["msg_id"],
        "session_id": row["session_id"],
        "session_name": row["session_name"] or row["session_id"],
        "sender_id": row["sender_id"] or "",
        "sender_name": row["sender_name"] or row["sender_id"] or "",
        "time": _time_str(row["create_time"]),
        "timestamp": row["create_time"],
        "type": row["type"],
        "type_name": row["type_name"],
        "content": content,
        "snippet": _snippet(searchable, tokens) if tokens else "",
        "is_send": int(row["is_send"] or 0),
        **({"transcript": row["transcript"]} if "transcript" in keys and row["transcript"] else {}),
    }


def _snippet(text: str, tokens: list[str], width: int = 80) -> str:
    if not text:
        return ""
    lower = text.lower()
    best = -1
    for token in tokens:
        pos = lower.find(token.lower())
        if pos >= 0 and (best < 0 or pos < best):
            best = pos
    if best < 0:
        return text[: width * 2] + ("…" if len(text) > width * 2 else "")
    start = max(0, best - width // 2)
    end = min(len(text), best + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end].replace("\n", " ") + suffix


def _fts_tokens(tokens: list[str], tokenizer: str) -> list[str]:
    if tokenizer != "trigram":
        return []
    return [t for t in tokens if len(t) >= 3]


def _fts_expression(tokens: list[str]) -> str:
    quoted = []
    for token in tokens:
        escaped = token.replace('"', '""')
        quoted.append(f'"{escaped}"')
    return " AND ".join(quoted)


def _query_messages(
    conn: sqlite3.Connection,
    tokens: list[str],
    session_id: str | None,
    sender: str | None,
    start: Any,
    end: Any,
    limit: int,
    offset: int,
    order: str,
    allow_fts: bool = True,
) -> list[sqlite3.Row]:
    where: list[str] = []
    params: list[Any] = []
    if session_id:
        where.append("m.session_id = ?")
        params.append(session_id)
    if sender:
        if sender in ("我", "me", "自己"):
            where.append("m.is_send = 1")
        else:
            like_sender = f"%{_escape_like(sender)}%"
            where.append("(m.sender_id = ? OR m.sender_name LIKE ? ESCAPE '\\')")
            params.extend([sender, like_sender])
    tw, tp = _time_where(start, end)
    where.extend(tw)
    params.extend(tp)

    meta = _meta(conn)
    tokenizer = meta.get("fts_tokenizer", "none")
    schema = meta.get("schema_version", "1")
    has_search_text = schema >= "2"
    has_voice_table = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_transcripts'"
    ).fetchone())
    text_column = "m.search_text" if has_search_text else "m.content"
    fts_tokens = _fts_tokens(tokens, tokenizer)
    use_fts = bool(fts_tokens) and allow_fts
    fts_expr = _fts_expression(fts_tokens) if use_fts else ""
    like_tokens = [t for t in tokens if not use_fts or t not in fts_tokens]

    for token in like_tokens:
        where.append(f"{text_column} LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(token)}%")

    select = (
        "SELECT m.id,m.msg_id,m.session_id,s.display_name AS session_name,"
        "m.sender_id,m.sender_name,m.create_time,m.type,m.type_name,m.content,m.is_send"
        + (",m.search_text" if has_search_text else "")
        + (",(SELECT text FROM voice_transcripts vt WHERE vt.msg_id=m.msg_id "
           "ORDER BY vt.updated_at DESC LIMIT 1) AS transcript" if has_voice_table else "")
        + " "
        "FROM messages m LEFT JOIN sessions s ON s.session_id=m.session_id"
    )
    if use_fts:
        select += " JOIN messages_fts ON messages_fts.rowid=m.id"
        where.insert(0, "messages_fts MATCH ?")
        params.insert(0, fts_expr)
    sql = select
    if where:
        sql += " WHERE " + " AND ".join(where)
    direction = "ASC" if str(order).lower() == "asc" else "DESC"
    sql += f" ORDER BY m.create_time {direction}, m.id {direction} LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        if not use_fts:
            raise
        # FTS query syntax may reject unusual punctuation; fall back to LIKE.
        return _query_messages(
            conn, tokens, session_id, sender, start, end, limit, offset, order,
            allow_fts=False,
        )


def _candidate_error(message: str, candidates: list[dict[str, Any]]) -> str:
    if candidates:
        return _error(message, candidates=candidates)
    return _error(message)


def _native_message(msg_id: int, account: str = "") -> dict[str, Any] | None:
    raw = _native(account).get(int(msg_id))
    if not raw:
        return None
    # The index already has contact/session display names; native raw rows do not.
    if _db_path(account).exists():
        conn = _connect(account)
        try:
            row = conn.execute(
                "SELECT m.sender_name,s.display_name AS session_name "
                "FROM messages m LEFT JOIN sessions s ON s.session_id=m.session_id WHERE m.msg_id=? LIMIT 1",
                (int(msg_id),),
            ).fetchone()
            if row:
                raw["sender_name"] = row["sender_name"] or ""
                raw["session_name"] = row["session_name"] or ""
        finally:
            conn.close()
    parsed = parse_message(raw)
    parsed["time"] = _time_str(parsed.get("timestamp") or 0)
    if raw.get("session_name"):
        parsed["session_name"] = raw["session_name"]
    return parsed


def _attachment_search(
    query: str,
    chat: str,
    kind: str,
    start_time: str,
    end_time: str,
    limit: int,
    offset: int,
    account: str = "",
) -> str:
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        session_id = ""
        if chat.strip():
            session_id, candidates = _resolve_session(conn, chat)
            if not session_id:
                return _candidate_error(f"未找到会话：{chat}", candidates)
    finally:
        conn.close()
    start_ms = _parse_time(start_time, end=False) or 0
    end_ms = _parse_time(end_time, end=True) or 0
    limit = _clamp(limit, 20, 1, 100)
    offset = _clamp(offset, 0, 0, 100000)
    rows = _native(account).search(
        session_id=session_id or "", query=query or "", kind=kind,
        start_ms=start_ms, end_ms=end_ms, limit=limit, offset=offset, order="desc",
        timeout_seconds=60,
    )
    items = []
    for raw in rows:
        parsed = parse_message(raw)
        items.append({
            "id": parsed["id"],
            "msg_id": parsed["msg_id"],
            "session_id": parsed["session_id"],
            "sender_id": parsed["sender_id"],
            "time": _time_str(parsed["timestamp"]),
            "timestamp": parsed["timestamp"],
            "kind": parsed["kind"],
            "summary": parsed["summary"],
            "details": parsed["details"],
            "local_status": "not_checked; use get_attachment",
        })
    return _json({"count": len(items), "limit": limit, "offset": offset, "items": items})


@mcp.tool(structured_output=False)
@_safe_tool
def search_files(
    query: str = "",
    chat: str = "",
    start_time: str = "",
    end_time: str = "",
    limit: int = 20,
    offset: int = 0,
    account: str = "",
) -> str:
    """搜索聊天中传输的文档和文件，可按文件名、会话和时间范围筛选。"""
    return _attachment_search(query, chat, "file", start_time, end_time, limit, offset, account)


@mcp.tool(structured_output=False)
@_safe_tool
def search_media(
    query: str = "",
    chat: str = "",
    kind: str = "media",
    start_time: str = "",
    end_time: str = "",
    limit: int = 20,
    offset: int = 0,
    account: str = "",
) -> str:
    """搜索图片、语音、视频、表情等媒体。kind 可选 media/image/voice/video/emoji/app/file/all。"""
    allowed = {"media", "image", "voice", "video", "emoji", "app", "file", "all"}
    if kind not in allowed:
        return _error(f"kind 必须是 {sorted(allowed)} 之一")
    return _attachment_search(query, chat, kind, start_time, end_time, limit, offset, account)


@mcp.tool(structured_output=False)
@_safe_tool
def get_message_detail(msg_id: int, check_local: bool = False, account: str = "") -> str:
    """按需读取一条消息的原始 XML 并解析为结构化内容；默认不检查附件是否已下载。"""
    try:
        parsed = _native_message(int(msg_id), account)
    except Exception as exc:
        return _error(f"读取消息失败：{type(exc).__name__}: {exc}")
    if not parsed:
        return _error(f"未找到消息：{msg_id}")
    if check_local:
        parsed["attachment"] = _media(account).resolve(parsed, check_local=True)
    return _json(parsed)


@mcp.tool(structured_output=False)
@_safe_tool
def get_attachment(msg_id: int, account: str = "") -> str:
    """核实消息附件是否真实存在，返回格式、大小和相对路径；不复制文件。"""
    try:
        parsed = _native_message(int(msg_id), account)
        if not parsed:
            return _error(f"未找到消息：{msg_id}")
        attachment = _media(account).resolve(parsed, check_local=True)
        return _json({
            "msg_id": parsed["msg_id"],
            "session_id": parsed["session_id"],
            "time": parsed["time"],
            "kind": parsed["kind"],
            "summary": parsed["summary"],
            "details": parsed["details"],
            "attachment": attachment,
        })
    except Exception as exc:
        return _error(f"读取附件失败：{type(exc).__name__}: {exc}")


@mcp.tool(structured_output=False)
@_safe_tool
def export_attachment(msg_id: int, account: str = "") -> str:
    """将已下载的附件安全复制到本机导出目录，返回路径、真实格式、大小和 SHA-256。"""
    try:
        parsed = _native_message(int(msg_id), account)
        if not parsed:
            return _error(f"未找到消息：{msg_id}")
        result = _media(account).export(parsed)
        result["summary"] = parsed["summary"]
        return _json(result)
    except Exception as exc:
        return _error(f"导出附件失败：{type(exc).__name__}: {exc}")


@mcp.tool(structured_output=False)
@_safe_tool
def read_attachment(msg_id: int, max_chars: int = 20000, account: str = "") -> str:
    """读取本地文档附件正文，支持 PDF/DOCX/PPTX/XLSX/TXT/HTML/JSON/XML/CSV。"""
    try:
        parsed = _native_message(int(msg_id), account)
        if not parsed:
            return _error(f"未找到消息：{msg_id}")
        exported = _media(account).export(parsed)
        if not exported.get("exported"):
            return _json(exported)
        result = read_document(exported["export_path"], max_chars=max_chars)
        result["attachment"] = {k: v for k, v in exported.items() if k != "summary"}
        result["summary"] = parsed["summary"]
        return _json(result)
    except Exception as exc:
        return _error(f"读取附件正文失败：{type(exc).__name__}: {exc}")


@mcp.tool(structured_output=False)
@_safe_tool
def get_chat_record(msg_id: int, account: str = "") -> str:
    """展开一条合并转发消息，返回逐条文本、来源、时间和嵌套记录。"""
    try:
        parsed = _native_message(int(msg_id), account)
    except Exception as exc:
        return _error(f"读取合并转发失败：{type(exc).__name__}: {exc}")
    if not parsed:
        return _error(f"未找到消息：{msg_id}")
    if parsed["kind"] != "forward":
        return _error(f"消息 {msg_id} 不是合并转发，而是 {parsed['kind']}")
    return _json({
        "msg_id": parsed["msg_id"],
        "session_id": parsed["session_id"],
        "time": parsed["time"],
        "summary": parsed["summary"],
        "forward": parsed["details"].get("forward", {}),
    })


@mcp.tool(structured_output=False)
@_safe_tool
def transcribe_voice(msg_id: int, language: str = "auto", threads: int = 4, account: str = "") -> str:
    """将微信 SILK 语音解码为 WAV，并用本机 SenseVoice 离线转写；不上传音频。"""
    if language not in {"auto", "zh", "en", "yue", "ja", "ko"}:
        return _error("language 可选 auto/zh/en/yue/ja/ko")
    try:
        parsed = _native_message(int(msg_id), account)
        if not parsed:
            return _error(f"未找到消息：{msg_id}")
        result = _voice(account).transcribe(parsed, language=language, threads=_clamp(threads, 4, 1, 8))
        if result.get("transcribed") and result.get("text"):
            try:
                _record_voice_transcript(account, parsed["msg_id"], language, result["text"], result.get("audio_sha256", ""))
                result["indexed_for_search"] = True
            except Exception as exc:
                result["indexed_for_search"] = False
                result["index_warning"] = f"{type(exc).__name__}: {exc}"
        result["msg_id"] = parsed["msg_id"]
        result["session_id"] = parsed["session_id"]
        result["time"] = parsed["time"]
        result["summary"] = parsed["summary"]
        return _json(result)
    except subprocess.CalledProcessError as exc:
        return _error(f"语音处理失败：{exc.stderr or exc}")
    except Exception as exc:
        return _error(f"语音转写失败：{type(exc).__name__}: {exc}")


def _record_voice_transcript(account: str, msg_id: int, language: str, text: str, sha256: str) -> None:
    """Store a local transcript and update the searchable copy of the index."""
    db_path = _db_path(account)
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        ensure_search_schema(conn)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO voice_transcripts(msg_id,language,text,audio_sha256,updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(msg_id,language) DO UPDATE SET "
            "text=excluded.text,audio_sha256=excluded.audio_sha256,updated_at=excluded.updated_at",
            (msg_id, language, text, sha256, now),
        )
        conn.execute(
            "UPDATE messages SET search_text=COALESCE(search_text,content) || char(10) || ? "
            "WHERE msg_id=? AND instr(COALESCE(search_text,content),?)=0",
            (text, msg_id, text),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def get_sync_status(account: str = "") -> str:
    """查看近实时同步状态：本地游标、原库最新 ID、待导入数和最近同步时间。"""
    data = _live(account).status()
    data["account_id"] = _context(account).account_id
    data["auto_import_seconds"] = AUTO_IMPORT_SECONDS
    data["read_only_source"] = True
    data["note"] = "只读读取原库；自动合并写入的是独立索引，不是微信数据库。"
    return _json(data)


@mcp.tool(structured_output=False)
@_safe_tool
def refresh_messages(timeout_seconds: int = 15, account: str = "") -> str:
    """立即让只读轮询器读取最新主库与 WAL，并把新增/更新消息合并进索引。"""
    result = _live(account).refresh(timeout_seconds)
    result["account_id"] = _context(account).account_id
    result["read_only_source"] = True
    return _json(result)


@mcp.tool(structured_output=False)
@_safe_tool
def get_status(account: str = "") -> str:
    """查看微信索引的数据规模、近实时同步状态、FTS 状态和可用工具。"""
    db_path = _db_path(account)
    if not db_path.exists():
        return _error(f"索引不存在：{db_path}。请先运行 build_index.py。")
    conn = _connect(account)
    try:
        meta = _meta(conn)
        groups = conn.execute("SELECT count(*) FROM sessions WHERE is_group=1").fetchone()[0]
        live_status = _live(account).status()
        context = _context(account)
        data = {
            "ready": True,
            "account_id": context.account_id,
            "android_user_id": context.user_id,
            "label": context.label,
            "nickname": context.nickname,
            "wechat_id": context.wechat_id,
            "wxid": context.wxid,
            "read_only": True,
            "snapshot_built_at": meta.get("built_at", ""),
            "schema_version": meta.get("schema_version", "1"),
            "watcher_status": live_status.get("watcher_status", "unknown"),
            "message_count": int(meta.get("message_count", 0) or 0),
            "session_count": int(meta.get("session_count", 0) or 0),
            "group_count": int(groups or 0),
            "contact_count": int(meta.get("contact_count", 0) or 0),
            "chatroom_member_count": int(meta.get("chatroom_member_count", 0) or 0),
            "fts_tokenizer": meta.get("fts_tokenizer", "none"),
            "db_size_mb": round(db_path.stat().st_size / 1024 / 1024, 1),
            "tools": [
                "get_status",
                "list_chats",
                "search_messages",
                "get_chat_history",
                "get_messages_by_date",
                "search_contacts",
                "get_contact",
                "list_group_members",
                "get_chat_stats",
                "export_chat",
                "get_sync_status",
                "refresh_messages",
                "search_files",
                "search_media",
                "get_message_detail",
                "get_attachment",
                "export_attachment",
                "read_attachment",
                "get_chat_record",
                "transcribe_voice",
                "list_wechat_accounts",
                "initialize_wechat",
            ],
            "voice_transcription": {
                "available": _voice(account).ready(),
                "local_only": True,
                "model": "SenseVoiceSmall-int8-local",
            },
            "live_sync": live_status,
            "note": "只读增量同步已支持；可调用 refresh_messages 立即刷新。不会发送微信消息。",
        }
        return _json(data)
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def list_wechat_accounts() -> str:
    """列出本机 Android 用户/分身中的微信账号、昵称/微信号，以及各账号的索引和读取器状态。"""
    discovery = None
    discovery_error = ""
    try:
        discovery = NATIVE.accounts(timeout_seconds=5)
    except Exception as exc:
        discovery_error = f"{type(exc).__name__}: {exc}"
    accounts = REGISTRY.status(discovery)
    configured = [row for row in accounts if row.get("configured")]
    initialized = bool(configured) and all(row.get("index_ready") for row in configured)
    return _json({
        "default_account": "default",
        "initialized": initialized,
        "needs_initialization": not initialized,
        "accounts": accounts,
        "discovery_error": discovery_error,
        "agent_message": (
            "微信 MCP 已初始化。"
            if initialized
            else "微信 MCP 尚未初始化。请告知用户需要先完成初始化；在 DSH-go 中调用 wechat_initialize，或按 docs/INSTALL.md 执行初始化。"
        ),
        "note": "所有查询工具可用 account 参数选择账号；缺省仍为 default。未配置账号不会自动读取。",
    })


@mcp.tool(structured_output=False)
@_safe_tool
def initialize_wechat(action: str = "status", install_voice: bool = False) -> str:
    """检查或准备微信 MCP 初始化；返回需要由 agent/用户执行的 Android 与 Ubuntu 步骤。"""
    if action not in ("status", "prepare"):
        return _error("action 可选 status/prepare")
    setup_dir = None
    for candidate in (BASE_DIR / "setup", BASE_DIR.parent / "setup"):
        if candidate.is_dir():
            setup_dir = candidate
            break
    prepared: dict[str, Any] = {}
    if action == "prepare":
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        target_bin = SHARED_DIR / "pkg" / "bin"
        target_bin.mkdir(parents=True, exist_ok=True)
        copied = []
        for source in sorted((BASE_DIR / "bin").glob("*")):
            if source.is_file():
                target = target_bin / source.name
                shutil.copy2(source, target)
                os.chmod(target, 0o700)
                copied.append(source.name)
        prepared["native_binaries_copied"] = copied
        if setup_dir:
            target_pkg = SHARED_DIR / "pkg"
            target_pkg.mkdir(parents=True, exist_ok=True)
            for name in ("android_install.sh", "import_accounts.py", "install_voice.sh"):
                source = setup_dir / name
                if source.is_file():
                    shutil.copy2(source, target_pkg / name)
            manifest = SHARED_DIR / "accounts" / "manifest.json"
            importer = setup_dir / "import_accounts.py"
            if manifest.is_file() and importer.is_file():
                run = subprocess.run(
                    [sys.executable, str(importer), "--manifest", str(manifest), "--data-dir", str(DATA_DIR)],
                    capture_output=True, text=True, timeout=60,
                )
                prepared["accounts_imported"] = run.returncode == 0
                REGISTRY._reload_if_changed()
            if install_voice:
                script = setup_dir / "install_voice.sh"
                if script.is_file():
                    run = subprocess.run(
                        ["sh", str(script), str(BASE_DIR)],
                        capture_output=True, text=True, timeout=300,
                    )
                    prepared["voice_install_ok"] = run.returncode == 0
                    if run.returncode != 0:
                        prepared["voice_install_error"] = (run.stderr or run.stdout)[-500:]

    accounts = REGISTRY.status()
    configured = [row for row in accounts if row.get("configured")]
    initialized = bool(configured) and all(row.get("index_ready") for row in configured)
    voice_ready = VOICE.ready()
    android_commands = [
        (
            "mkdir -p /data/local/tmp/wechat-mcp; "
            "for b in wxlive wxquery wxexport wxaccounts; do "
            "cp /sdcard/Download/DSH-Go/wechat-mcp/pkg/bin/$b /data/local/tmp/wechat-mcp/$b; "
            "chmod 700 /data/local/tmp/wechat-mcp/$b; done; "
            "/data/local/tmp/wechat-mcp/wxaccounts"
        ),
    ]
    return _json({
        "initialized": initialized,
        "needs_initialization": not initialized,
        "action": action,
        "data_dir": str(DATA_DIR),
        "shared_dir": str(SHARED_DIR),
        "voice_ready": voice_ready,
        "accounts": accounts,
        "prepared": prepared,
        "android_commands": android_commands,
        "agent_message": (
            "微信 MCP 已初始化。"
            if initialized
            else "微信 MCP 尚未初始化。请告知用户需要先完成初始化；"
                 "在 DSH-go 中调用 wechat_initialize，或按 docs/INSTALL.md 执行初始化步骤。"
        ),
        "next_step": (
            "Run the Android command via mcp__phone__android_shell, then call "
            "initialize_wechat(action='prepare') again; build each account index as documented."
            if not initialized
            else "Use mcp__wechat__get_status/list_wechat_accounts."
        ),
    })


@mcp.tool(structured_output=False)
@_safe_tool
def list_chats(query: str = "", limit: int = 30, offset: int = 0, account: str = "") -> str:
    """列出微信会话。query 可按备注名、群名、wxid 片段搜索；按最后消息时间倒序。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        limit = _clamp(limit, 30, 1, 200)
        offset = _clamp(offset, 0, 0, 100000)
        where = []
        params: list[Any] = []
        if query.strip():
            like = f"%{_escape_like(query.strip())}%"
            where.append(
                "(display_name LIKE ? ESCAPE '\\' OR session_id LIKE ? ESCAPE '\\' "
                "OR last_message LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])
        sql = (
            "SELECT session_id,display_name,is_group,message_count,last_time,last_message,"
            "last_type,last_sender_name,unread FROM sessions"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY last_time DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = conn.execute(sql, params).fetchall()
        items = []
        for r in rows:
            items.append(
                {
                    "session_id": r["session_id"],
                    "display_name": r["display_name"],
                    "is_group": bool(r["is_group"]),
                    "message_count": r["message_count"],
                    "last_time": _time_str(r["last_time"]),
                    "last_timestamp": r["last_time"],
                    "last_message": (r["last_message"] or "")[:160],
                    "last_sender_name": r["last_sender_name"] or "",
                    "unread": r["unread"] or 0,
                }
            )
        return _json({"count": len(items), "limit": limit, "offset": offset, "chats": items})
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def search_messages(
    query: str,
    chat: str = "",
    sender: str = "",
    start_time: str = "",
    end_time: str = "",
    limit: int = 20,
    offset: int = 0,
    order: str = "desc",
    account: str = "",
) -> str:
    """全文搜索聊天记录。query 支持空格分隔多词 AND；可限定会话、发送者、时间范围。"""
    tokens = [t for t in (query or "").split() if t]
    if not tokens:
        return _error("query 不能为空")
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        limit = _clamp(limit, 20, 1, 200)
        offset = _clamp(offset, 0, 0, 100000)
        session_id = None
        if chat.strip():
            session_id, candidates = _resolve_session(conn, chat)
            if not session_id:
                return _candidate_error(f"未找到会话：{chat}", candidates)
        rows = _query_messages(
            conn,
            tokens,
            session_id,
            sender.strip() or None,
            start_time,
            end_time,
            limit,
            offset,
            order,
        )
        items = [_message_dict(r, tokens) for r in rows]
        return _json(
            {
                "count": len(items),
                "limit": limit,
                "offset": offset,
                "has_more": len(items) == limit,
                "messages": items,
            }
        )
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def get_chat_history(
    chat: str,
    limit: int = 50,
    offset: int = 0,
    start_time: str = "",
    end_time: str = "",
    order: str = "asc",
    account: str = "",
) -> str:
    """读取某个会话最近的聊天记录。默认取最近 limit 条并按时间正序返回；可用时间范围过滤。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        session_id, candidates = _resolve_session(conn, chat)
        if not session_id:
            return _candidate_error(f"未找到会话：{chat}", candidates)
        limit = _clamp(limit, 50, 1, 500)
        offset = _clamp(offset, 0, 0, 100000)
        rows = _query_messages(
            conn,
            [],
            session_id,
            None,
            start_time,
            end_time,
            limit,
            offset,
            "desc",
        )
        if str(order).lower() != "desc":
            rows = list(reversed(rows))
        session = conn.execute(
            "SELECT session_id,display_name,is_group,message_count,last_time,unread "
            "FROM sessions WHERE session_id=?",
            (session_id,),
        ).fetchone()
        items = [_message_dict(r) for r in rows]
        return _json(
            {
                "chat": dict(session) if session else {"session_id": session_id},
                "count": len(items),
                "limit": limit,
                "offset": offset,
                "messages": items,
            }
        )
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def get_messages_by_date(
    date: str,
    chat: str = "",
    limit: int = 100,
    offset: int = 0,
    order: str = "asc",
    account: str = "",
) -> str:
    """按日期读取消息（date 格式 YYYY-MM-DD），可限定会话；适合做某天的聊天摘要。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        return _error("date 需要 YYYY-MM-DD")
    conn = _connect(account)
    try:
        limit = _clamp(limit, 100, 1, 500)
        offset = _clamp(offset, 0, 0, 100000)
        session_id = None
        if chat.strip():
            session_id, candidates = _resolve_session(conn, chat)
            if not session_id:
                return _candidate_error(f"未找到会话：{chat}", candidates)
        rows = _query_messages(
            conn, [], session_id, None, date, date, limit, offset, order
        )
        items = [_message_dict(r) for r in rows]
        return _json(
            {
                "date": date,
                "count": len(items),
                "limit": limit,
                "offset": offset,
                "messages": items,
            }
        )
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def search_contacts(query: str, limit: int = 30, account: str = "") -> str:
    """搜索联系人和群（按备注名、昵称、微信号、别名）。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    if not (query or "").strip():
        return _error("query 不能为空")
    conn = _connect(account)
    try:
        limit = _clamp(limit, 30, 1, 200)
        like = f"%{_escape_like(query.strip())}%"
        rows = conn.execute(
            "SELECT c.username,c.display_name,c.nickname,c.remark,c.alias,c.type,"
            "s.session_id,s.is_group FROM contacts c LEFT JOIN sessions s ON s.session_id=c.username "
            "WHERE c.display_name LIKE ? ESCAPE '\\' OR c.nickname LIKE ? ESCAPE '\\' "
            "OR c.alias LIKE ? ESCAPE '\\' OR c.username LIKE ? ESCAPE '\\' "
            "ORDER BY c.display_name LIMIT ?",
            (like, like, like, like, limit),
        ).fetchall()
        items = [dict(r) for r in rows]
        return _json({"count": len(items), "contacts": items})
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def get_contact(name: str, account: str = "") -> str:
    """查看一个联系人/群的详细信息。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        username, candidates = _resolve_contact(conn, name)
        if not username:
            return _candidate_error(f"未找到联系人：{name}", candidates)
        row = conn.execute(
            "SELECT c.username,c.display_name,c.nickname,c.remark,c.alias,c.type,"
            "s.session_id,s.is_group,s.message_count,s.last_time,s.unread "
            "FROM contacts c LEFT JOIN sessions s ON s.session_id=c.username WHERE c.username=?",
            (username,),
        ).fetchone()
        if not row:
            return _error(f"未找到联系人：{name}")
        data = dict(row)
        data["last_time"] = _time_str(data.get("last_time") or 0)
        return _json(data)
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def list_group_members(chat: str, limit: int = 200, account: str = "") -> str:
    """列出群成员。chat 可以是群名或群 session_id。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        session_id, candidates = _resolve_session(conn, chat)
        if not session_id:
            return _candidate_error(f"未找到群：{chat}", candidates)
        if not session_id.endswith("@chatroom"):
            return _error(f"不是群聊：{session_id}")
        limit = _clamp(limit, 200, 1, 1000)
        rows = conn.execute(
            "SELECT member_id,display_name,source FROM chatroom_members "
            "WHERE chatroom_id=? ORDER BY display_name LIMIT ?",
            (session_id, limit),
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT sender_id AS member_id, MAX(sender_name) AS display_name, 'message_sender' AS source "
                "FROM messages WHERE session_id=? AND sender_id<>'' AND sender_id<>'me' "
                "GROUP BY sender_id ORDER BY MAX(create_time) DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        items = [dict(r) for r in rows]
        return _json(
            {
                "chatroom_id": session_id,
                "count": len(items),
                "source": "chatroom_table" if items and items[0].get("source") == "chatroom_table" else "derived",
                "members": items,
            }
        )
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def get_chat_stats(
    chat: str,
    start_time: str = "",
    end_time: str = "",
    account: str = "",
) -> str:
    """统计某个会话的消息数、时间范围、类型分布、活跃成员和小时分布。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        session_id, candidates = _resolve_session(conn, chat)
        if not session_id:
            return _candidate_error(f"未找到会话：{chat}", candidates)
        tw, tp = _time_where(start_time, end_time)
        where = "WHERE session_id=?" + ((" AND " + " AND ".join(tw)) if tw else "")
        params = [session_id] + tp
        total, first_ts, last_ts = conn.execute(
            f"SELECT count(*),min(create_time),max(create_time) FROM messages {where}", params
        ).fetchone()
        types = conn.execute(
            f"SELECT type_name,count(*) AS n FROM messages {where} GROUP BY type_name "
            "ORDER BY n DESC LIMIT 12",
            params,
        ).fetchall()
        senders = conn.execute(
            f"SELECT sender_name,count(*) AS n FROM messages {where} GROUP BY sender_name "
            "ORDER BY n DESC LIMIT 12",
            params,
        ).fetchall()
        offset_ms = int((dt.datetime.now(tz=LOCAL_TZ).utcoffset() or dt.timedelta()).total_seconds() * 1000)
        hours = conn.execute(
            f"SELECT ((create_time+?)/3600000)%24 AS hour,count(*) AS n FROM messages {where} "
            "GROUP BY hour ORDER BY hour",
            [*params, offset_ms],
        ).fetchall()
        return _json(
            {
                "chat": session_id,
                "message_count": total,
                "first_time": _time_str(first_ts or 0),
                "last_time": _time_str(last_ts or 0),
                "type_counts": [dict(r) for r in types],
                "top_senders": [dict(r) for r in senders],
                "hourly": [dict(r) for r in hours],
            }
        )
    finally:
        conn.close()


@mcp.tool(structured_output=False)
@_safe_tool
def export_chat(
    chat: str,
    start_time: str = "",
    end_time: str = "",
    limit: int = 500,
    format: str = "markdown",
    offset: int = 0,
    account: str = "",
) -> str:
    """导出某个会话的聊天记录（默认 Markdown，单次最多 2000 条，可继续分页）。"""
    if not _db_path(account).exists():
        return _error("索引不存在，请先运行 build_index.py。")
    conn = _connect(account)
    try:
        session_id, candidates = _resolve_session(conn, chat)
        if not session_id:
            return _candidate_error(f"未找到会话：{chat}", candidates)
        limit = _clamp(limit, 500, 1, 2000)
        offset = _clamp(offset, 0, 0, 100000)
        rows = _query_messages(conn, [], session_id, None, start_time, end_time, limit + 1, offset, "asc")
        has_more = len(rows) > limit
        rows = rows[:limit]
        session = conn.execute(
            "SELECT display_name FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        name = session["display_name"] if session else session_id
        if str(format).lower() == "json":
            return _json(
                {
                    "chat": session_id,
                    "display_name": name,
                    "count": len(rows),
                    "offset": offset,
                    "has_more": has_more,
                    "truncated": has_more,
                    "next_offset": offset + len(rows) if has_more else None,
                    "messages": [_message_dict(r) for r in rows],
                }
            )
        lines = [f"# {name}（{session_id}）", ""]
        for r in rows:
            item = _message_dict(r)
            content = (item["content"] or "").replace("\n", "  \n")
            if item.get("transcript"):
                content += "  \n> 本机语音转写：" + item["transcript"].replace("\n", "  \n")
            lines.append(f"- **{item['time']} {item['sender_name']}**：{content}")
        return _json(
            {
                "chat": session_id,
                "display_name": name,
                "count": len(rows),
                "offset": offset,
                "has_more": has_more,
                "truncated": has_more,
                "next_offset": offset + len(rows) if has_more else None,
                "format": "markdown",
                "markdown": "\n".join(lines),
            }
        )
    finally:
        conn.close()


def _auto_import_loop() -> None:
    """Import batches produced by the native reader; never reads WeChat directly."""
    while True:
        for context in REGISTRY.all():
            try:
                live = LIVE if context.account_id == "default" else context.live
                if not context.db_path.exists() or not live.live_file.exists():
                    continue
                result = live.import_latest()
                if not result.get("ok"):
                    print(f"[wechat-live:{context.account_id}] {result.get('error', 'import failed')}", file=__import__("sys").stderr)
            except Exception as exc:
                print(f"[wechat-live:{context.account_id}] {type(exc).__name__}", file=__import__("sys").stderr)
        time.sleep(max(1.0, AUTO_IMPORT_SECONDS))


if __name__ == "__main__":
    threading.Thread(target=_auto_import_loop, name="wechat-live-import", daemon=True).start()
    mcp.run(transport="stdio")
