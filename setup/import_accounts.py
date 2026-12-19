#!/usr/bin/env python3
"""Create accounts.json from the non-secret manifest produced by wxaccounts."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

SHARED = Path("/sdcard/Download/DSH-Go/wechat-mcp")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default=str(SHARED / "accounts" / "manifest.json"))
    parser.add_argument("--data-dir", default=str(Path.home() / ".dsh" / "wechat-mcp"))
    args = parser.parse_args()
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    data_dir = Path(args.data_dir)
    rows = []
    used_default = False
    for row in manifest.get("accounts", []):
        if not row.get("openable"):
            continue
        user_id = int(row.get("user_id") or 0)
        account_id = str(row.get("account_id") or "")
        if user_id == 0 and not used_default:
            used_default = True
            rows.append({
                "id": "default",
                "label": row.get("label") or "主用户当前账号",
                "nickname": row.get("nickname") or "",
                "wechat_id": row.get("wechat_id") or "",
                "wxid": row.get("wxid") or "",
                "user_id": user_id,
                "account_hash": row.get("account_hash_prefix", ""),
                "db_path": "wechat_index.db",
                "live_file": row.get("pending_file", ""),
                "trigger_file": row.get("trigger_file", ""),
                "query_dir": row.get("query_dir", ""),
                "export_dir": row.get("export_dir", ""),
                "voice_cache": "voice-cache",
                "aliases": ["main", "me"],
            })
        else:
            rows.append({
                "id": account_id,
                "label": row.get("label") or account_id,
                "nickname": row.get("nickname") or "",
                "wechat_id": row.get("wechat_id") or "",
                "wxid": row.get("wxid") or "",
                "user_id": user_id,
                "account_hash": row.get("account_hash_prefix", ""),
                "db_path": f"accounts/{account_id}/wechat_index.db",
                "live_file": row.get("pending_file", ""),
                "trigger_file": row.get("trigger_file", ""),
                "query_dir": row.get("query_dir", ""),
                "export_dir": row.get("export_dir", ""),
                "voice_cache": f"voice-cache/{account_id}",
                "aliases": [f"u{user_id}", "clone"] if user_id != 0 else [],
            })
    if not rows:
        rows.append({
            "id": "default", "label": "主用户当前账号", "user_id": 0,
            "db_path": "wechat_index.db", "voice_cache": "voice-cache", "aliases": ["main", "me"],
        })
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / "accounts.json"
    target.write_text(json.dumps({"accounts": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {target} with {len(rows)} account(s)")


if __name__ == "__main__":
    main()
