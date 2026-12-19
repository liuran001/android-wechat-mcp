# Agent installation guide

This document is written for an agent installing or repairing Android WeChat MCP on a dsh-go / Ubuntu-on-Android device. Read it before running setup commands.

## Safety rules

1. Never read, print, copy into chat, or commit account keys, `/data/local/tmp/wechat-mcp/accounts/*.env`, chat indexes, chat text, or voice audio.
2. Never hook, inject, read WeChat process memory, or modify WeChat's databases/WAL. The native tools open the source read-only.
3. Ask the user before deleting exports, rebuilding indexes, or enabling phone control. Phone shell commands require the user's native confirmation.
4. If phone control returns `locked`, do not retry the same command. Tell the user to enable phone control/Shizuku in dsh-go, then continue.
5. Keep the repository free of runtime data. `.gitignore` must exclude `data/`, `*.db`, `*.silk`, `*.wav`, `*.env`, logs, and `voice-venv/`.

## 1. DSH-go one-click path

Install both bundles from the repository:

- repository root: MCP plugin `@local/android-wechat-mcp`
- `dsh-setup/`: Host initializer `@local/android-wechat-setup`

After installation and reload:

1. Call `wechat_initialize(mode="status")`.
2. If `initialized=false`, call `wechat_initialize(mode="full")`.
3. If it returns `errorCode: "locked"`, tell the user to enable dsh-go phone control/Shizuku and run `wechat_initialize(mode="full")` again.
4. If it returns `no verified key` or no openable accounts, tell the user to confirm WeChat is logged in and root/Shizuku is available.
5. Verify with `mcp__wechat__list_wechat_accounts()` and `mcp__wechat__get_status()`.

The initializer:

- copies `server/bin/*` and `setup/*` to `/sdcard/Download/DSH-Go/wechat-mcp/pkg/`;
- calls the phone shell tool to install `wxlive`, `wxquery`, `wxexport`, `wxaccounts` to `/data/local/tmp/wechat-mcp`;
- runs `wxaccounts` (read-only discovery and key verification);
- imports the non-secret manifest into `$DSH_HOME/wechat-mcp/accounts.json`;
- exports each openable account to a root-private plaintext snapshot, builds its isolated index, starts its read-only reader, and deletes the plaintext snapshot;
- prepares the local PILK/SenseVoice runtime unless `install_voice=false`.

If the user has already initialized and all configured indexes exist, `mode="full"` returns immediately without calling the phone tool.

## 2. Standalone MCP path

### 2.1 Prerequisites

- Android device with root or Shizuku; Ubuntu 24.04 environment (dsh-go) or a Linux host with access to the device's shared storage and native helpers.
- Python 3.12 with the packages in `server/requirements.txt`.
- `gcc`, SQLCipher headers, OpenSSL, pthread for rebuilding native helpers.
- Node.js and `sherpa-onnx-node` only if local voice transcription is needed.
- `pilk==0.2.4` in an isolated voice virtual environment.

Install Python dependencies:

```sh
python3 -m pip install -r server/requirements.txt
```

### 2.2 Native helpers

Prebuilt static ARM64 binaries are in `server/bin/`. On another architecture rebuild:

```sh
gcc -static -O2 -DSQLITE_HAS_CODEC -I/usr/include/sqlcipher \
  server/src/wxlive.c -lsqlcipher -lcrypto -lpthread -ldl -lm -o server/bin/wxlive
gcc -static -O2 -DSQLITE_HAS_CODEC -I/usr/include/sqlcipher \
  server/src/wxquery.c -lsqlcipher -lcrypto -lpthread -ldl -lm -o server/bin/wxquery
gcc -static -O2 -DSQLITE_HAS_CODEC -I/usr/include/sqlcipher \
  server/src/wxexport.c -lsqlcipher -lcrypto -lpthread -ldl -lm -o server/bin/wxexport
gcc -static -O2 -DSQLITE_HAS_CODEC -I/usr/include/sqlcipher \
  server/src/wxaccounts.c -lsqlcipher -lcrypto -lpthread -ldl -lm -o server/bin/wxaccounts
```

Copy helpers to shared storage and run the Android-side installer with root/Shizuku:

```sh
mkdir -p /sdcard/Download/DSH-Go/wechat-mcp/pkg/bin
cp server/bin/* /sdcard/Download/DSH-Go/wechat-mcp/pkg/bin/
# On Android shell:
sh /sdcard/Download/DSH-Go/wechat-mcp/pkg/android_install.sh
```

The installer runs `wxaccounts`; it writes keys only to root-private env files and a non-secret manifest to `/sdcard/Download/DSH-Go/wechat-mcp/accounts/manifest.json`.

### 2.3 Import accounts and build indexes

```sh
python3 setup/import_accounts.py --data-dir "$HOME/.dsh/wechat-mcp"
```

For each openable account, export a plaintext snapshot on Android (use the account env file, never put the key in a command line), copy it to shared storage, build the index, then delete the snapshot.

Example for account `<account>`:

```sh
# Android shell
set -a
. /data/local/tmp/wechat-mcp/accounts/<account>.env
set +a
cp "$WX_SOURCE_DB" "/data/local/tmp/wechat-mcp/accounts/<account>.source.db"
WX_KEY="$WX_KEY" /data/local/tmp/wechat-mcp/wxexport \
  "/data/local/tmp/wechat-mcp/accounts/<account>.source.db" \
  "/data/local/tmp/wechat-mcp/accounts/<account>.plain.db"
mkdir -p "/sdcard/Download/DSH-Go/wechat-mcp/accounts/<account>"
cp "/data/local/tmp/wechat-mcp/accounts/<account>.plain.db" \
  "/sdcard/Download/DSH-Go/wechat-mcp/accounts/<account>/EnMicroMsg.plain.db"
rm -f "/data/local/tmp/wechat-mcp/accounts/<account>.source.db" \
      "/data/local/tmp/wechat-mcp/accounts/<account>.plain.db"
```

```sh
# Ubuntu
python3 server/build_index.py \
  --source "/sdcard/Download/DSH-Go/wechat-mcp/accounts/<account>/EnMicroMsg.plain.db" \
  --out "$HOME/.dsh/wechat-mcp/accounts/<account>/wechat_index.db"
rm -f "/sdcard/Download/DSH-Go/wechat-mcp/accounts/<account>/EnMicroMsg.plain.db"
```

The main account index is `$HOME/.dsh/wechat-mcp/wechat_index.db`.

### 2.4 Start readers

```sh
setsid sh -c 'set -a; . /data/local/tmp/wechat-mcp/accounts/<account>.env; set +a; exec /data/local/tmp/wechat-mcp/wxlive' \
  </dev/null >>/data/local/tmp/wechat-mcp/accounts/<account>-watch.log 2>&1 &
```

Start one reader per account. The reader opens the WeChat database read-only and publishes incremental batches to shared storage. The MCP server merges them into its isolated index.

### 2.5 Voice runtime

```sh
sh setup/install_voice.sh server
```

This creates `$HOME/.dsh/wechat-mcp/voice-venv`, installs `pilk==0.2.4`, and downloads/verifies the pinned local SenseVoice int8 and Silero VAD assets. Transcription runs locally and does not upload audio.

### 2.6 Run the standalone MCP server

Set the runtime environment:

```sh
export WECHAT_DATA_DIR="$HOME/.dsh/wechat-mcp"
export WECHAT_MCP_DB="$WECHAT_DATA_DIR/wechat_index.db"
export WECHAT_ACCOUNTS_CONFIG="$WECHAT_DATA_DIR/accounts.json"
export WECHAT_VOICE_CACHE="$WECHAT_DATA_DIR/voice-cache"
export WECHAT_VOICE_PYTHON="$WECHAT_DATA_DIR/voice-venv/bin/python"
export WECHAT_SHARED_DIR="/sdcard/Download/DSH-Go/wechat-mcp"
export WECHAT_LIVE_FILE="$WECHAT_SHARED_DIR/pending.json"
export WECHAT_LIVE_TRIGGER="$WECHAT_SHARED_DIR/live.trigger"
export WECHAT_QUERY_DIR="$WECHAT_SHARED_DIR/queries"
python3 server/server.py
```

Use this in the MCP client configuration:

```json
{
  "mcpServers": {
    "wechat": {
      "command": "/opt/python/bin/python3",
      "args": ["/path/to/android-wechat-mcp/server/server.py"],
      "env": {
        "WECHAT_DATA_DIR": "/root/.dsh/wechat-mcp",
        "WECHAT_MCP_DB": "/root/.dsh/wechat-mcp/wechat_index.db",
        "WECHAT_ACCOUNTS_CONFIG": "/root/.dsh/wechat-mcp/accounts.json",
        "WECHAT_VOICE_CACHE": "/root/.dsh/wechat-mcp/voice-cache",
        "WECHAT_VOICE_PYTHON": "/root/.dsh/wechat-mcp/voice-venv/bin/python"
      }
    }
  }
}
```

## 3. Uninitialized behavior

The server checks that the selected account's index exists. If it does not, every query tool returns:

```json
{
  "error": "wechat_mcp_not_initialized",
  "initialized": false,
  "needs_initialization": true,
  "agent_message": "微信 MCP 尚未初始化。请告知用户需要先完成初始化；在 DSH-go 中调用 wechat_initialize，或按 docs/INSTALL.md 执行初始化。"
}
```

When you see this, tell the user that initialization is required; do not silently fall back to another account or try to read the WeChat database without keys. Offer `wechat_initialize(mode="full")` in dsh-go or the manual steps above.

## 4. Verification checklist

- `mcp__wechat__list_wechat_accounts()` shows configured accounts, `nickname`/`wechat_id`/`wxid` when available, and `index_ready=true`.
- `mcp__wechat__get_status()` shows `ready=true`, `watcher_status=healthy`, `pending_at_source=0`.
- `mcp__wechat__search_messages("keyword", limit=1)` returns without error.
- `mcp__wechat__export_chat(..., limit=1)` reports `has_more`/`next_offset` correctly.
- `mcp__wechat__transcribe_voice(msg_id)` works only for messages whose local voice original still exists.
- `python3 -m unittest` in `server/` passes the synthetic tests.

## 5. Common failures

| Symptom | Meaning / action |
|---|---|
| `errorCode: "locked"` from phone shell | User has not enabled phone control/Shizuku. Ask them to enable it; do not retry blindly. |
| `wechat_mcp_not_initialized` | No local index. Run `wechat_initialize(mode="full")` or manual setup. |
| No openable accounts | WeChat not logged in, root not available, or key verification failed. Do not guess keys. |
| `watcher_status=stale` | `wxlive` stopped or phone rebooted. Restart the reader for that account. |
| `pending_at_source` stays high | MCP server not consuming the batch; check the server process and shared `pending.json`. |
| Native query timeout | The native helper is busy or the query is expensive; retry after checking reader health. |
| `read_attachment` says no local original | The message metadata exists but the file was not downloaded or was cleaned. |
| Voice unavailable | Voice venv/model not prepared; run `setup/install_voice.sh`. |
| DSH plugin not active | Check both bundles are installed and selected; reload; verify `mcp__wechat__*` and `wechat_initialize` exist. |

## 6. Privacy check before publishing changes

Run at least:

```sh
git grep -nE 'WX_KEY=|/accounts/.*\.env|chatroom|wxid_|<your real chat keyword>'
git status --short
```

Do not commit `data/`, `*.db`, `*.silk`, `*.wav`, `voice-venv/`, `accounts.json`, exports, logs, or root-private env files. If a secret was ever committed, rotate it and remove it from history; a normal delete is not enough.
