#!/usr/bin/env python3
"""Isolated, configuration-only contexts for Android users and WeChat clones."""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from live_sync import LiveSync
from media_resolver import MediaResolver
from native_query import NativeQueryClient
from voice_transcribe import VoiceTranscriber

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("WECHAT_DATA_DIR", BASE_DIR / "data"))
SHARED_DIR = Path(os.environ.get("WECHAT_SHARED_DIR", "/sdcard/Download/DSH-Go/wechat-mcp"))
ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


class NotInitializedError(BaseException):
    """Raised when an account has no local index yet; handled by the MCP wrapper."""

    def __init__(self, context: "AccountContext"):
        super().__init__(f"wechat account {context.account_id} is not initialized")
        self.context = context


@dataclass
class AccountContext:
    account_id: str
    user_id: int
    account_hash: str
    label: str
    db_path: Path
    live_file: Path
    trigger_file: Path
    query_dir: Path
    export_dir: Path
    voice_cache: Path
    aliases: tuple[str, ...] = ()
    nickname: str = ""
    wechat_id: str = ""
    wxid: str = ""
    live: LiveSync | None = None
    native: NativeQueryClient | None = None
    media: MediaResolver | None = None
    voice: VoiceTranscriber | None = None

    def initialize(self) -> None:
        if self.live is None:
            self.live = LiveSync(self.db_path)
            self.live.live_file = self.live_file
            self.live.trigger_file = self.trigger_file
            self.live.live_dir = self.live_file.parent
        if self.native is None:
            self.native = NativeQueryClient(self.query_dir)
        if self.media is None:
            self.media = MediaResolver(self.native)
        if self.voice is None:
            self.voice = VoiceTranscriber(self.media, cache_dir=self.voice_cache)


class AccountRegistry:
    def __init__(self, default_db: Path):
        self.default_db = Path(default_db)
        self.config_path = Path(os.environ.get(
            "WECHAT_ACCOUNTS_CONFIG", DATA_DIR / "accounts.json"
        ))
        self.manifest_path = SHARED_DIR / "accounts" / "manifest.json"
        self._contexts: dict[str, AccountContext] = {}
        self._aliases: dict[str, str] = {}
        self._lock = threading.Lock()
        self._config_stamp: tuple[int, int] | None = None
        self._load()

    @staticmethod
    def _path(value: str, default: Path) -> Path:
        if not value:
            return default
        path = Path(value)
        return path if path.is_absolute() else DATA_DIR / path

    def _load(self) -> None:
        shared = SHARED_DIR
        config: dict[str, Any] = {"accounts": []}
        if self.config_path.exists():
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
        rows = config.get("accounts") or [{}]
        if not rows:
            rows = [{}]
        for raw in rows:
            account_id = str(raw.get("id") or "default")
            if not ACCOUNT_ID.fullmatch(account_id):
                raise ValueError(f"invalid account id: {account_id!r}")
            user_id = int(raw.get("user_id") or 0)
            account_hash = str(raw.get("account_hash") or "")
            live_file = self._path(raw.get("live_file", ""), shared / "pending.json")
            trigger_file = self._path(raw.get("trigger_file", ""), shared / "live.trigger")
            query_dir = self._path(raw.get("query_dir", ""), shared / "queries")
            export_dir = self._path(raw.get("export_dir", ""), shared / "exports")
            voice_cache = self._path(raw.get("voice_cache", ""), DATA_DIR / "voice-cache")
            db_path = self._path(raw.get("db_path", ""), self.default_db)
            context = AccountContext(
                account_id=account_id,
                user_id=user_id,
                account_hash=account_hash,
                label=str(raw.get("label") or ("主用户当前账号" if account_id == "default" else account_id)),
                db_path=db_path,
                live_file=live_file,
                trigger_file=trigger_file,
                query_dir=query_dir,
                export_dir=export_dir,
                voice_cache=voice_cache,
                aliases=tuple(str(x) for x in raw.get("aliases", []) if ACCOUNT_ID.fullmatch(str(x))),
                nickname=str(raw.get("nickname") or ""),
                wechat_id=str(raw.get("wechat_id") or ""),
                wxid=str(raw.get("wxid") or ""),
            )
            self._contexts[account_id] = context
            self._aliases[account_id] = account_id
            for alias in context.aliases:
                self._aliases[alias] = account_id
        if "default" not in self._contexts:
            raise ValueError("accounts configuration must contain the default account")
        try:
            stat = self.config_path.stat()
            self._config_stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._config_stamp = None

    def _reload_if_changed(self) -> None:
        try:
            stat = self.config_path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        if stamp == self._config_stamp:
            return
        with self._lock:
            try:
                stat = self.config_path.stat()
                current = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                current = None
            if current != self._config_stamp:
                self._contexts.clear()
                self._aliases.clear()
                self._load()

    def get(self, account: str = "", require_initialized: bool = False) -> AccountContext:
        self._reload_if_changed()
        account_id = self._aliases.get(account or "default")
        if not account_id:
            raise ValueError(f"unknown_wechat_account:{account}")
        context = self._contexts[account_id]
        with self._lock:
            context.initialize()
        if require_initialized and not context.db_path.is_file():
            raise NotInitializedError(context)
        return context

    def all(self) -> list[AccountContext]:
        return [self.get(account_id, require_initialized=False) for account_id in list(self._contexts)]

    def status(self, discovery: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        discovered: dict[str, dict[str, Any]] = {}
        if discovery is None and self.manifest_path.exists():
            try:
                discovery = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                discovery = None
        if discovery:
            for row in discovery.get("accounts", []):
                discovered[f"{row.get('user_id')}:{row.get('account_hash_prefix', row.get('account_hash', ''))}"] = row
        result = []
        configured_keys = set()
        for context in self.all():
            key = f"{context.user_id}:{context.account_hash[:8]}"
            configured_keys.add(key)
            live = context.live.status() if context.live and context.db_path.exists() else {"watcher_status": "unknown"}
            discovered_row = discovered.get(key, {})
            result.append({
                "account_id": context.account_id,
                "aliases": list(context.aliases),
                "user_id": context.user_id,
                "account_hash": context.account_hash,
                "label": context.label,
                "nickname": discovered_row.get("nickname") or context.nickname,
                "wechat_id": discovered_row.get("wechat_id") or context.wechat_id,
                "wxid": discovered_row.get("wxid") or context.wxid,
                "configured": True,
                "index_ready": context.db_path.is_file(),
                "db_path": str(context.db_path),
                "voice_cache": str(context.voice_cache),
                "watcher_status": live.get("watcher_status", "unknown"),
                "pending_at_source": live.get("pending_at_source"),
                "source_present": bool(discovered.get(key, {}).get("source_present", True)),
                "openable": bool(discovered.get(key, {}).get("openable", True)),
            })
        for key, row in discovered.items():
            if key in configured_keys:
                continue
            result.append({
                "account_id": row.get("account_id"),
                "user_id": row.get("user_id"),
                "account_hash": row.get("account_hash_prefix", row.get("account_hash", "")),
                "label": row.get("label") or row.get("user_label") or f"Android 用户 {row.get('user_id')}",
                "nickname": row.get("nickname") or "",
                "wechat_id": row.get("wechat_id") or "",
                "wxid": row.get("wxid") or "",
                "configured": False,
                "index_ready": False,
                "source_present": row.get("source_present", False),
                "openable": bool(row.get("openable", False)),
                "watcher_status": "not_configured",
                "reason": (
                    "key verified; build an isolated index and start its reader"
                    if row.get("openable")
                    else "no verified key for this account; cannot read it read-only yet"
                ),
            })
        return result
