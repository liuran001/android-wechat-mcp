# Android WeChat MCP

只读查询 Android 微信聊天记录与附件的 MCP 服务，同时提供 DSH-go 插件和一键初始化工具。

- 不 Hook、不注入、不读取微信进程内存、不修改微信数据、不发送消息。
- 支持机主账号、Android 多用户、微信分身账号选择。
- 账号发现会只读读取本人昵称、微信号和 wxid（来自 `userinfo`/`rcontact`，不输出密钥）。
- 支持近实时增量同步、全文搜索、分页导出、文件/媒体解析、合并转发展开。
- 支持本机 SILK 解码和 SenseVoice 离线语音转写；音频不上传。
- 合并转发正文和语音转写可进入全文检索。

## 仓库内容

```text
server/                独立 MCP 服务、解析器、同步、语音 worker
server/bin/            wxlive / wxquery / wxexport / wxaccounts 原生工具
server/src/            原生工具源码
server/tests/          合成数据测试
setup/                 账号导入、Android 安装、语音环境脚本
dsh-setup/             独立的 DSH-go 一键初始化插件
docs/INSTALL.md        手动安装说明
AGENT_INSTALL.md       给 agent 的安装/排障说明
```

根目录本身是 DSH MCP bundle；`server/` 也可以作为独立 MCP 使用，不依赖 DSH。

## 安装方式

### DSH-go 插件（推荐）

1. 在 DSH 的 Plugins 页面添加两个本地目录：
   - 仓库根目录（MCP 插件）
   - `dsh-setup/`（一键初始化插件）
2. 重新加载插件。
3. 调用 Host 工具 `wechat_initialize(mode="status")` 检查状态。
4. 如果尚未初始化，调用 `wechat_initialize(mode="full")`。它会通过手机 shell 工具安装原生助手、发现账号、构建索引、启动读取器并准备语音环境。
5. 如果手机操控被锁定，工具会返回明确错误；请让用户在 dsh-go 中开启手机操控/Shizuku 后重试。

如果用户只安装了插件但还没初始化，调用任何 `mcp__wechat__*` 工具都会返回类似：

```json
{
  "error": "wechat_mcp_not_initialized",
  "needs_initialization": true,
  "agent_message": "微信 MCP 尚未初始化。请告知用户需要先完成初始化；在 DSH-go 中调用 wechat_initialize，或按 docs/INSTALL.md 执行初始化。"
}
```

agent 应把这条信息转告用户，并引导用户运行初始化。

### 独立 MCP

```sh
python3 -m pip install -r server/requirements.txt
# 原生工具已随仓库提供；不同架构可按 docs/INSTALL.md 重新编译。
export WECHAT_DATA_DIR="$HOME/.dsh/wechat-mcp"
export WECHAT_MCP_DB="$WECHAT_DATA_DIR/wechat_index.db"
export WECHAT_ACCOUNTS_CONFIG="$WECHAT_DATA_DIR/accounts.json"
export WECHAT_VOICE_CACHE="$WECHAT_DATA_DIR/voice-cache"
export WECHAT_VOICE_PYTHON="$WECHAT_DATA_DIR/voice-venv/bin/python"
python3 server/server.py
```

MCP 客户端配置示例：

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

完整的 Android 权限、账号发现、索引构建、读取器启动和语音环境步骤见 [docs/INSTALL.md](docs/INSTALL.md)；让 agent 自动安装/排障时读 [AGENT_INSTALL.md](AGENT_INSTALL.md)。

## 初始化工具

MCP 侧工具 `initialize_wechat(action="status"|"prepare")`：

- `status`：检查数据目录、账号、索引、读取器和语音环境；
- `prepare`：创建数据目录、把原生工具和安装脚本复制到共享目录、导入已发现的账号，并可准备语音环境；
- 返回 `android_commands` 和明确的 `agent_message`，便于 agent 继续执行手机侧步骤。

DSH-go 侧 Host 工具 `wechat_initialize(mode="status"|"discover"|"full")`：

- `status`：只检查，不调用手机；
- `discover`：调用手机 shell 重新发现账号；
- `full`：完整初始化；已经初始化的设备会直接返回，不重复构建索引。

## 数据与隐私

运行时数据默认放在 `$DSH_HOME/wechat-mcp`：

```text
wechat_index.db
accounts.json
accounts/<account>/wechat_index.db
voice-cache/
voice-venv/
```

仓库不包含任何真实账号密钥、聊天索引、聊天内容、语音文件、模型权重或导出文件。账号密钥只保存在手机 root 私有环境文件（`/data/local/tmp/wechat-mcp/accounts/*.env`），不进入仓库、MCP 参数、日志或工具输出。`.gitignore` 已排除数据、索引、音频、日志和环境文件。

## 测试

```sh
cd server
python3 -m unittest -v \
  tests/test_live_sync.py tests/test_media.py tests/test_voice.py \
  tests/test_search.py tests/test_accounts.py
```

测试只使用合成消息和临时目录，不读取真实聊天内容。

## 已知限制

- 原生读取需要手机 root/Shizuku；首次初始化需要用户开启手机操控。
- 没有通过密钥验证的账号只显示为不可读，不会猜测或绕过。
- 微信中删除的消息、较旧的消息修改、联系人改名和群成员变化不能完整增量同步。
- 历史合并转发全文需要运行 `server/backfill_forward_search.py` 或重建索引。
- 附件可能只有元数据没有本地原件；图片可能只有缩略图，视频可能只有封面。
- 语音转写受方言、噪声、重叠说话和专有名词影响。
- 手机重启或读取器退出后需要重新启动 `wxlive`。

## License

MIT
