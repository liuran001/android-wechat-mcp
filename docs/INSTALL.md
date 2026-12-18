# 手动安装与初始化

本页面向人工操作；让 agent 自动安装或排障时请读 [AGENT_INSTALL.md](../AGENT_INSTALL.md)。

## 1. 安装插件

### DSH-go

在 DSH 的 Plugins 页面添加两个本地目录：

- 仓库根目录（`@local/android-wechat-mcp`，MCP 插件）
- `dsh-setup/`（`@local/android-wechat-setup`，一键初始化插件）

重新加载后，如果手机操控已开启，调用 Host 工具：

```text
wechat_initialize(mode="full")
```

如果手机操控返回 `locked`，先在 dsh-go 中开启手机操控/Shizuku，再重试。

### 独立 MCP

```sh
python3 -m pip install -r server/requirements.txt
export WECHAT_DATA_DIR="$HOME/.dsh/wechat-mcp"
export WECHAT_MCP_DB="$WECHAT_DATA_DIR/wechat_index.db"
export WECHAT_ACCOUNTS_CONFIG="$WECHAT_DATA_DIR/accounts.json"
export WECHAT_VOICE_CACHE="$WECHAT_DATA_DIR/voice-cache"
export WECHAT_VOICE_PYTHON="$WECHAT_DATA_DIR/voice-venv/bin/python"
python3 server/server.py
```

## 2. 手机侧原生工具

仓库自带 ARM64 静态二进制。其他架构可用 `server/src/*.c` 重新编译，命令见 [AGENT_INSTALL.md](../AGENT_INSTALL.md)。

把 `server/bin/*` 复制到共享目录，并在 root/Shizuku 的 Android shell 中执行：

```sh
sh /sdcard/Download/DSH-Go/wechat-mcp/pkg/android_install.sh
```

脚本会安装 `wxlive`、`wxquery`、`wxexport`、`wxaccounts` 并运行账号发现。密钥只写入 root 私有 env 文件，共享目录只放不含密钥的 `manifest.json`。

## 3. 账号配置与索引

```sh
python3 setup/import_accounts.py --data-dir "$HOME/.dsh/wechat-mcp"
```

对每个可读账号，用该账号的 env 文件在 Android 侧导出明文快照到共享目录，在 Ubuntu 侧运行：

```sh
python3 server/build_index.py \
  --source "/sdcard/Download/DSH-Go/wechat-mcp/accounts/<account>/EnMicroMsg.plain.db" \
  --out "$HOME/.dsh/wechat-mcp/accounts/<account>/wechat_index.db"
```

完成后删除共享明文快照。机主账号索引位于 `$HOME/.dsh/wechat-mcp/wechat_index.db`。

## 4. 启动读取器

```sh
setsid sh -c 'set -a; . /data/local/tmp/wechat-mcp/accounts/<account>.env; set +a; exec /data/local/tmp/wechat-mcp/wxlive' \
  </dev/null >>/data/local/tmp/wechat-mcp/accounts/<account>-watch.log 2>&1 &
```

每个账号启动一个读取器。手机重启后需要重新启动。

## 5. 语音环境

```sh
sh setup/install_voice.sh server
```

需要本地 `pilk==0.2.4`、DSH 的 `sherpa-onnx-node` 和 SenseVoice/Silero 模型。日常转写不联网、不上传音频。

## 6. 未初始化提示

如果用户只安装插件但没有初始化，`mcp__wechat__*` 工具会返回 `wechat_mcp_not_initialized` 和 `agent_message`，agent 应告知用户先初始化。不要绕过账号密钥或直接读取微信主库。

## 7. 验证

```text
mcp__wechat__list_wechat_accounts()
mcp__wechat__get_status()
mcp__wechat__search_messages("关键词", limit=1)
```

确认 `index_ready=true`、`watcher_status=healthy`、`pending_at_source=0`。合成测试：

```sh
cd server
python3 -m unittest -v tests/test_live_sync.py tests/test_media.py tests/test_voice.py tests/test_search.py tests/test_accounts.py
```
