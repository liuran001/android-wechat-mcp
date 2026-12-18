#!/usr/bin/env python3
"""Incrementally merge native Android reader batches into the local MCP index.

Only the index is written. The original WeChat database is opened by the native
reader with SQLITE_OPEN_READONLY; no WeChat file is modified here.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from build_index import (
    TYPE_NAMES,
    ensure_fts_triggers,
    ensure_search_schema,
    extract_group_prefix,
    parse_content,
    searchable_message_text,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_LIVE_DIR = Path("/sdcard/Download/DSH-Go/wechat-mcp")


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


class LiveSync:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.live_dir = Path(os.environ.get("WECHAT_LIVE_DIR", DEFAULT_LIVE_DIR))
        self.live_file = Path(os.environ.get("WECHAT_LIVE_FILE", self.live_dir / "live.json"))
        self.trigger_file = Path(os.environ.get("WECHAT_LIVE_TRIGGER", self.live_dir / "live.trigger"))
        self.lock_path = self.db_path.parent / ".live-import.lock"
        self._lock_file = None
        self._thread_lock = threading.Lock()

    def _acquire(self) -> bool:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = open(self.lock_path, "a+b")
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self._lock_file.close()
            self._lock_file = None
            return False

    def _release(self) -> None:
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_file.close()
                self._lock_file = None

    @staticmethod
    def _meta(conn: sqlite3.Connection) -> dict[str, str]:
        return {r[0]: r[1] for r in conn.execute("SELECT key,value FROM meta")}

    def status(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "enabled": True,
            "live_file_present": self.live_file.exists(),
        }
        if self.db_path.exists():
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            try:
                meta = self._meta(conn)
                for key in (
                    "live_cursor",
                    "live_source_max_msgid",
                    "live_batch_generated_at_ms",
                    "live_last_import_at",
                    "live_last_new",
                    "live_last_updated",
                    "live_total_new",
                    "live_total_updated",
                ):
                    if key in meta:
                        result[key] = meta[key]
                result["message_count"] = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
            finally:
                conn.close()
        if self.live_file.exists():
            try:
                st = self.live_file.stat()
                result["live_file_updated_at"] = dt.datetime.fromtimestamp(
                    st.st_mtime, tz=dt.datetime.now().astimezone().tzinfo
                ).isoformat(timespec="seconds")
                with open(self.live_file, "rb") as f:
                    # Read only the small fixed header; message bodies stay out of status.
                    head = f.read(512).decode("utf-8", "ignore")
                import re
                match = re.search(r'"source_max_msgid":(\d+)', head)
                if match:
                    result["source_max_msgid"] = int(match.group(1))
                match = re.search(r'"generated_at_ms":(\d+)', head)
                if match:
                    result["live_batch_generated_at_ms"] = int(match.group(1))
            except OSError:
                pass
        if "source_max_msgid" not in result and result.get("live_source_max_msgid"):
            result["source_max_msgid"] = int(result["live_source_max_msgid"])
        try:
            cursor = int(result.get("live_cursor") or 0)
            source_max = int(result.get("source_max_msgid") or 0)
            result["pending_at_source"] = max(0, source_max - cursor)
        except Exception:
            result["pending_at_source"] = None
        generated_ms = int(result.get("live_batch_generated_at_ms") or 0)
        if generated_ms:
            age = max(0.0, time.time() - generated_ms / 1000)
            result["last_batch_age_seconds"] = round(age, 1)
            result["watcher_status"] = "stale" if age > 90 else "healthy"
        else:
            result["watcher_status"] = "unknown"
        return result

    def _load_batch(self) -> tuple[dict[str, Any], int]:
        st = self.live_file.stat()
        if st.st_size > 128 * 1024 * 1024:
            raise RuntimeError("live batch too large")
        with open(self.live_file, "r", encoding="utf-8") as f:
            batch = json.load(f)
        if batch.get("schema") != 1 or not isinstance(batch.get("messages"), list):
            raise RuntimeError("unknown live batch schema")
        if not isinstance(batch.get("conversations", []), list):
            raise RuntimeError("invalid conversations field")
        return batch, st.st_mtime_ns

    def import_latest(self, force: bool = False) -> dict[str, Any]:
        # The MCP server can call refresh from a worker thread while the automatic
        # importer is active. Serialize users of this instance's file-handle field;
        # flock still protects against other LiveSync instances and processes.
        with self._thread_lock:
            return self._import_latest(force=force)

    def _import_latest(self, force: bool = False) -> dict[str, Any]:
        if not self.db_path.exists():
            return {"ok": False, "error": "index_not_found"}
        if not self.live_file.exists():
            return {"ok": True, "enabled": False, "imported": 0}
        if not self._acquire():
            return {"ok": True, "already_running": True}
        try:
            batch, file_mtime_ns = self._load_batch()
            generated = int(batch.get("generated_at_ms") or 0)
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            try:
                prior_meta = self._meta(conn)
                prior_generated = int(prior_meta.get("live_batch_generated_at_ms") or 0)
                if not force and generated <= prior_generated:
                    self.live_file.unlink(missing_ok=True)  # acknowledge a recovered duplicate
                    return {"ok": True, "skipped": True, "imported": 0}

                ensure_search_schema(conn)
                conn.commit()
                ensure_fts_triggers(conn)
                conn.execute("BEGIN IMMEDIATE")
                inserted = 0
                updated = 0
                unchanged = 0
                affected: set[str] = set()
                needed_names: set[str] = set()
                prepared: list[dict[str, Any]] = []
                for raw in batch["messages"]:
                    if not isinstance(raw, dict):
                        continue
                    msg_id = int(raw.get("msg_id") or raw.get("id") or 0)
                    row_id = int(raw.get("id") or msg_id)
                    talker = str(raw.get("session_id") or "")
                    if msg_id <= 0 or not talker:
                        continue
                    is_send = int(raw.get("is_send") or 0)
                    create_time = int(raw.get("create_time") or 0)
                    msg_type = int(raw.get("type") or 0) & 0xFFFF
                    raw_text = str(raw.get("content") or "")
                    trans_content = raw.get("trans_content") or ""
                    is_group = talker.endswith("@chatroom")
                    if is_send:
                        sender_id, sender_name = "me", "我"
                    elif is_group:
                        parsed, raw_text = extract_group_prefix(raw_text, msg_type)
                        sender_id = parsed or ""
                        sender_name = sender_id or "群成员"
                    else:
                        sender_id = talker
                        sender_name = talker
                    if sender_id and sender_id != "me":
                        needed_names.add(sender_id)
                    if is_group:
                        needed_names.add(talker)
                    text = parse_content(raw_text, msg_type)
                    search_text = searchable_message_text(raw_text, msg_type, trans_content)
                    prepared.append(
                        {
                            "id": row_id,
                            "msg_id": msg_id,
                            "session_id": talker,
                            "sender_id": sender_id,
                            "sender_name": sender_name,
                            "create_time": create_time,
                            "type": msg_type,
                            "type_name": TYPE_NAMES.get(msg_type, f"消息类型{msg_type}"),
                            "content": text,
                            "search_text": search_text,
                            "is_send": is_send,
                            "msg_svr_id": int(raw.get("msg_svr_id") or 0),
                            "img_path": str(raw.get("img_path") or ""),
                        }
                    )
                    affected.add(talker)

                names: dict[str, str] = {}
                ids = sorted(needed_names)
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    if not chunk:
                        continue
                    placeholders = ",".join("?" for _ in chunk)
                    for username, display_name in conn.execute(
                        f"SELECT username,display_name FROM contacts WHERE username IN ({placeholders})",
                        chunk,
                    ):
                        names[username] = display_name or username
                for item in prepared:
                    if item["sender_id"] in names:
                        item["sender_name"] = names[item["sender_id"]]
                    values = (
                        item["id"], item["msg_id"], item["session_id"], item["sender_id"],
                        item["sender_name"], item["create_time"], item["type"], item["type_name"],
                        item["content"], item["search_text"], item["is_send"], item["msg_svr_id"], item["img_path"],
                    )
                    old = conn.execute(
                        "SELECT msg_id,session_id,sender_id,sender_name,create_time,type,type_name,"
                        "content,search_text,is_send,msg_svr_id,img_path FROM messages WHERE id=?",
                        (item["id"],),
                    ).fetchone()
                    if old is not None and tuple(old) == values[1:]:
                        unchanged += 1
                        continue  # avoid unnecessary FTS delete+insert on overlap reads
                    conn.execute(
                        "INSERT INTO messages(id,msg_id,session_id,sender_id,sender_name,"
                        "create_time,type,type_name,content,search_text,is_send,msg_svr_id,img_path) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET msg_id=excluded.msg_id,"
                        "session_id=excluded.session_id,sender_id=excluded.sender_id,"
                        "sender_name=excluded.sender_name,create_time=excluded.create_time,"
                        "type=excluded.type,type_name=excluded.type_name,content=excluded.content,"
                        "search_text=excluded.search_text,"
                        "is_send=excluded.is_send,msg_svr_id=excluded.msg_svr_id,img_path=excluded.img_path",
                        values,
                    )
                    if old is None:
                        inserted += 1
                    else:
                        updated += 1

                unread = {
                    str(row.get("session_id")): int(row.get("unread") or 0)
                    for row in batch.get("conversations", [])
                    if isinstance(row, dict) and row.get("session_id")
                }
                for session_id in affected:
                    stats = conn.execute(
                        "SELECT count(*) AS n,max(create_time) AS last_time FROM messages WHERE session_id=?",
                        (session_id,),
                    ).fetchone()
                    last = conn.execute(
                        "SELECT create_time,type,content,sender_name FROM messages "
                        "WHERE session_id=? ORDER BY create_time DESC,id DESC LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    existing = conn.execute(
                        "SELECT display_name,unread FROM sessions WHERE session_id=?", (session_id,)
                    ).fetchone()
                    display_name = (
                        names.get(session_id)
                        or (existing["display_name"] if existing else "")
                        or session_id
                    )
                    if last:
                        last_time = int(last["create_time"] or 0)
                        last_type = int(last["type"] or 0)
                        last_message = str(last["content"] or "")[:200].replace("\n", " ")
                        last_sender = str(last["sender_name"] or "")
                    else:
                        last_time = int(stats["last_time"] or 0)
                        last_type = 0
                        last_message = ""
                        last_sender = ""
                    conn.execute(
                        "INSERT INTO sessions(session_id,display_name,is_group,message_count,"
                        "last_time,last_message,last_type,last_sender_name,unread) "
                        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                        "display_name=excluded.display_name,is_group=excluded.is_group,"
                        "message_count=excluded.message_count,last_time=excluded.last_time,"
                        "last_message=excluded.last_message,last_type=excluded.last_type,"
                        "last_sender_name=excluded.last_sender_name,unread=excluded.unread",
                        (
                            session_id, display_name, 1 if session_id.endswith("@chatroom") else 0,
                            int(stats["n"] or 0), last_time, last_message, last_type, last_sender,
                            unread.get(session_id, int(existing["unread"] or 0) if existing else 0),
                        ),
                    )

                total_now = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
                session_now = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
                cursor_now = max(
                    int(prior_meta.get("live_cursor") or prior_meta.get("message_count") or 0),
                    int(batch.get("cursor_after") or 0),
                )
                # Existing indexes do not have live_cursor: derive from max msg_id, never count.
                if not prior_meta.get("live_cursor"):
                    cursor_now = max(
                        conn.execute("SELECT COALESCE(MAX(msg_id),0) FROM messages").fetchone()[0],
                        int(batch.get("cursor_after") or 0),
                    )
                total_new = int(prior_meta.get("live_total_new") or 0) + inserted
                total_updated = int(prior_meta.get("live_total_updated") or 0) + updated
                meta_rows = {
                    "message_count": str(total_now),
                    "session_count": str(session_now),
                    "live_cursor": str(cursor_now),
                    "live_source_max_msgid": str(int(batch.get("source_max_msgid") or 0)),
                    "live_batch_generated_at_ms": str(generated),
                    "live_file_mtime_ns": str(file_mtime_ns),
                    "live_last_import_at": _now_iso(),
                    "live_last_new": str(inserted),
                    "live_last_updated": str(updated),
                    "live_total_new": str(total_new),
                    "live_total_updated": str(total_updated),
                }
                conn.executemany(
                    "INSERT INTO meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    list(meta_rows.items()),
                )
                conn.commit()
                # Acknowledge only after the index commit. The native reader never
                # overwrites this file while it exists, so no batch can be lost.
                self.live_file.unlink(missing_ok=True)
                return {
                    "ok": True,
                    "imported": inserted + updated,
                    "inserted": inserted,
                    "updated": updated,
                    "unchanged": unchanged,
                    "cursor": cursor_now,
                    "source_max_msgid": int(batch.get("source_max_msgid") or 0),
                    "generated_at_ms": generated,
                    "message_count": total_now,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            self._release()

    def refresh(self, timeout_seconds: int = 15) -> dict[str, Any]:
        """Request an immediate native read and merge the newly published batch."""
        timeout_seconds = max(1, min(30, int(timeout_seconds)))
        before = 0
        if self.live_file.exists():
            try:
                batch, _ = self._load_batch()
                before = int(batch.get("generated_at_ms") or 0)
            except Exception:
                before = 0
        # Drain any older pending batch before asking the native reader for more.
        self.import_latest(force=False)
        if not before:
            status = self.status()
            before = int(status.get("live_batch_generated_at_ms") or 0)
        self.live_dir.mkdir(parents=True, exist_ok=True)
        # Contents are only a monotonic marker, not instructions to the native reader.
        tmp = self.trigger_file.with_suffix(".tmp")
        tmp.write_text(str(time.time_ns()), encoding="ascii")
        os.replace(tmp, self.trigger_file)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                if self.live_file.exists():
                    batch, _ = self._load_batch()
                    if int(batch.get("generated_at_ms") or 0) > before:
                        result = self.import_latest(force=True)
                        result["refresh"] = "completed" if result.get("ok") else "failed"
                        return result
                else:
                    # The automatic importer may have consumed the batch first.
                    status = self.status()
                    if int(status.get("live_batch_generated_at_ms") or 0) > before:
                        return {
                            "ok": True,
                            "refresh": "completed",
                            "imported_by": "auto",
                            "cursor": int(status.get("live_cursor") or 0),
                            "source_max_msgid": int(status.get("source_max_msgid") or 0),
                            "message_count": int(status.get("message_count") or 0),
                        }
            except (OSError, ValueError, json.JSONDecodeError):
                pass
            time.sleep(0.2)
        result = self.import_latest(force=False)
        result.update(
            {
                "refresh": "timeout",
                "error": "native watcher did not publish a new batch; it may be stopped",
            }
        )
        return result
