// DSH-go one-click initializer for Android WeChat MCP.
// It only orchestrates documented, read-only setup steps; it never reads keys.
const { defineTool } = await import('@deepseek-ai/dsh-tools').catch(
  () => import('/opt/dsh/node_modules/@deepseek-ai/dsh-tools/lib/index.js'),
)
import { promises as fs } from 'node:fs'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath } from 'node:url'

const execFileAsync = promisify(execFile)
const rootDir = path.dirname(fileURLToPath(import.meta.url))
const wechatBundleDir = process.env.WECHAT_BUNDLE_DIR
  || path.join(process.env.DSH_HOME || path.join(os.homedir(), '.dsh'), 'profiles', process.env.DSH_PROFILE || 'web', 'node_modules', '@local/android-wechat-mcp')
const serverDir = path.join(wechatBundleDir, 'server')
const setupDir = path.join(wechatBundleDir, 'setup')
const dataDir = process.env.WECHAT_DATA_DIR
  || path.join(process.env.DSH_HOME || path.join(os.homedir(), '.dsh'), 'wechat-mcp')
const sharedDir = process.env.WECHAT_SHARED_DIR || '/sdcard/Download/DSH-Go/wechat-mcp'
const python = process.env.WECHAT_PYTHON || '/opt/python/bin/python3'
const phoneTool = 'mcp__phone__android_shell'

export const name = 'android-wechat-setup'
export const inject = ['tools']

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

async function pathExists(file) {
  try {
    await fs.access(file)
    return true
  } catch {
    return false
  }
}

async function runPhone(ctx, exec, command, timeout = 60000) {
  const batch = await ctx.tools.execute({
    calls: [{
      type: 'tool-call',
      id: `wechat-init-${Date.now()}-${Math.random().toString(16).slice(2)}`,
      name: phoneTool,
      arguments: JSON.stringify({ command, timeout_ms: timeout }),
    }],
    signal: exec.signal,
    agent: exec.agent,
  })
  const outcome = batch.results[0]?.result
  if (!outcome) throw new Error('phone shell returned no result')
  const text = (outcome.content || []).map((block) => block.text || '').join('\n').trim()
  if (outcome.isError) throw new Error(text || 'phone shell failed')
  return text
}

async function copyNativeTools() {
  const target = path.join(sharedDir, 'pkg', 'bin')
  await fs.mkdir(target, { recursive: true })
  for (const name of ['wxlive', 'wxquery', 'wxexport', 'wxaccounts']) {
    const source = path.join(serverDir, 'bin', name)
    const destination = path.join(target, name)
    await fs.copyFile(source, destination)
    await fs.chmod(destination, 0o700)
  }
  const pkg = path.join(sharedDir, 'pkg')
  for (const name of ['android_install.sh', 'import_accounts.py', 'install_voice.sh']) {
    const source = path.join(setupDir, name)
    if (await pathExists(source)) await fs.copyFile(source, path.join(pkg, name))
  }
}

async function readManifest() {
  const file = path.join(sharedDir, 'accounts', 'manifest.json')
  if (!await pathExists(file)) return null
  return JSON.parse(await fs.readFile(file, 'utf8'))
}

async function importAccounts() {
  const importer = path.join(setupDir, 'import_accounts.py')
  const manifest = path.join(sharedDir, 'accounts', 'manifest.json')
  if (!await pathExists(importer) || !await pathExists(manifest)) return false
  await execFileAsync(python, [
    importer, '--manifest', manifest, '--data-dir', dataDir,
  ], { timeout: 60000, maxBuffer: 4 * 1024 * 1024 })
  return true
}

async function discover(ctx, exec) {
  await copyNativeTools()
  await runPhone(ctx, exec, [
    'mkdir -p /data/local/tmp/wechat-mcp;',
    'for b in wxlive wxquery wxexport wxaccounts; do',
    'cp /sdcard/Download/DSH-Go/wechat-mcp/pkg/bin/$b /data/local/tmp/wechat-mcp/$b;',
    'chmod 700 /data/local/tmp/wechat-mcp/$b; done;',
    '/data/local/tmp/wechat-mcp/wxaccounts',
  ].join(' '), 60000)
  await importAccounts()
  return await readManifest()
}

async function accountStatus() {
  const file = path.join(dataDir, 'accounts.json')
  if (!await pathExists(file)) return []
  const config = JSON.parse(await fs.readFile(file, 'utf8'))
  const result = []
  for (const row of config.accounts || []) {
    const db = path.isAbsolute(row.db_path || '')
      ? row.db_path
      : path.join(dataDir, row.db_path || '')
    result.push({
      account_id: row.id,
      label: row.label || row.id,
      user_id: row.user_id || 0,
      index_ready: await pathExists(db),
      db_path: db,
    })
  }
  return result
}

async function exportAndBuild(ctx, exec, row) {
  const accountId = row.account_id
  const envFile = `/data/local/tmp/wechat-mcp/accounts/${accountId}.env`
  const accountDir = path.join(sharedDir, 'accounts', accountId)
  const plain = path.join(accountDir, 'EnMicroMsg.plain.db')
  const done = path.join(accountDir, '.export.done')
  const failed = path.join(accountDir, '.export.failed')
  const log = path.join(accountDir, 'export.log')
  await fs.mkdir(accountDir, { recursive: true })
  for (const file of [plain, done, failed, log]) await fs.rm(file, { force: true })
  const command = [
    `setsid sh -c 'set -a; . ${envFile}; set +a;`,
    `d=/data/local/tmp/wechat-mcp/accounts;`,
    `cp "$WX_SOURCE_DB" "$d/${accountId}.source.db";`,
    `WX_KEY="$WX_KEY" /data/local/tmp/wechat-mcp/wxexport "$d/${accountId}.source.db" "$d/${accountId}.plain.db" > ${log} 2>&1;`,
    `rc=$?;`,
    `if [ $rc -eq 0 ]; then cp "$d/${accountId}.plain.db" ${plain} && touch ${done} || touch ${failed};`,
    `else touch ${failed}; fi;`,
    `rm -f "$d/${accountId}.source.db" "$d/${accountId}.plain.db"' </dev/null >/dev/null 2>&1 &`,
  ].join(' ')
  await runPhone(ctx, exec, command, 10000)
  const deadline = Date.now() + 15 * 60 * 1000
  while (Date.now() < deadline) {
    if (await pathExists(done)) break
    if (await pathExists(failed)) {
      let detail = ''
      try { detail = (await fs.readFile(log, 'utf8')).slice(-500) } catch { /* ignore */ }
      throw new Error(`export failed for ${accountId}: ${detail}`)
    }
    await sleep(2000)
  }
  if (!await pathExists(done)) throw new Error(`export timeout for ${accountId}`)
  const index = row.user_id === 0
    ? path.join(dataDir, 'wechat_index.db')
    : path.join(dataDir, 'accounts', accountId, 'wechat_index.db')
  await fs.mkdir(path.dirname(index), { recursive: true })
  await execFileAsync(python, [
    path.join(serverDir, 'build_index.py'), '--source', plain, '--out', index,
  ], { timeout: 30 * 60 * 1000, maxBuffer: 8 * 1024 * 1024 })
  await fs.rm(plain, { force: true })
  const cursor = await execFileAsync(python, [
    '-c',
    "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute(\"select value from meta where key='live_cursor'\").fetchone()[0])",
    index,
  ], { timeout: 60000 })
  const cursorFile = path.join(sharedDir, 'accounts', `${accountId}.cursor`)
  await fs.writeFile(cursorFile, `${String(cursor.stdout).trim()}\n`, 'utf8')
  const watchLog = path.join(accountDir, 'watch.log')
  const start = [
    `setsid sh -c 'set -a; . ${envFile}; set +a;`,
    `WX_STATE=${cursorFile}; export WX_STATE;`,
    `exec /data/local/tmp/wechat-mcp/wxlive' </dev/null >>${watchLog} 2>&1 &`,
  ].join(' ')
  await runPhone(ctx, exec, start, 10000)
  await sleep(2000)
  return index
}

async function ensureVoice() {
  const script = path.join(setupDir, 'install_voice.sh')
  if (!await pathExists(script)) return { ready: false, error: 'install_voice.sh missing' }
  try {
    await execFileAsync('sh', [script, serverDir], { timeout: 10 * 60 * 1000, maxBuffer: 8 * 1024 * 1024 })
    return { ready: true }
  } catch (error) {
    return { ready: false, error: String(error.message || error).slice(-500) }
  }
}

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'wechat_initialize',
    description: 'Initialize the Android WeChat MCP on this DSH-go device. Checks setup status and, when needed, installs native helpers via the phone shell, discovers WeChat users/clones, builds indexes, starts read-only readers, and prepares local voice support. Use mode=status to only inspect; mode=discover to refresh accounts without building indexes.',
    parameters: {
      mode: {
        type: 'string',
        description: 'full (default), status, or discover',
      },
      install_voice: {
        type: 'boolean',
        description: 'Also prepare the local voice runtime/model during full initialization (default true).',
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: true,
        properties: {
          message: { type: 'string', required: true },
        },
      },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }],
    },
    async execute(args, exec) {
      const mode = args.mode || 'full'
      if (!['full', 'status', 'discover'].includes(mode)) {
        return { message: 'mode 只能是 full、status 或 discover', needs_initialization: true }
      }
      if (mode !== 'status' && !await pathExists(path.join(serverDir, 'server.py'))) {
        return {
          message: '未找到 Android WeChat MCP 主插件，请先安装 @local/android-wechat-mcp。',
          initialized: false,
          needs_initialization: true,
          agent_message: '请告知用户需要先安装主 MCP 插件；一键初始化插件不能单独完成初始化。',
        }
      }
      const accountsBefore = await accountStatus()
      if (mode === 'status') {
        const initialized = accountsBefore.some((row) => row.index_ready)
        return {
          message: initialized ? '微信 MCP 已初始化。' : '微信 MCP 尚未初始化。',
          initialized,
          needs_initialization: !initialized,
          data_dir: dataDir,
          accounts: accountsBefore,
          agent_message: initialized
            ? '可以直接调用 mcp__wechat__get_status 或 list_wechat_accounts。'
            : '请告知用户需要先初始化；可以调用 wechat_initialize(mode="full") 或按 docs/INSTALL.md 操作。',
        }
      }
      const alreadyInitialized = accountsBefore.length > 0
        && accountsBefore.every((row) => row.index_ready)
      if (mode === 'full' && alreadyInitialized) {
        return {
          message: '微信 MCP 已初始化，无需重复构建索引。',
          initialized: true,
          needs_initialization: false,
          already_initialized: true,
          data_dir: dataDir,
          accounts: accountsBefore,
          agent_message: '可以直接调用 mcp__wechat__get_status 或 list_wechat_accounts。',
        }
      }
      try {
        const manifest = await discover(ctx, exec)
        if (!manifest) {
          return {
            message: '原生账号发现未返回 manifest，可能缺少 root/Shizuku 或手机操控权限。',
            initialized: false,
            needs_initialization: true,
            agent_message: '请告知用户需要开启手机操控/root 或按 docs/INSTALL.md 手动初始化。',
          }
        }
        if (mode === 'discover') {
          const accounts = await accountStatus()
          return {
            message: '已刷新 Android 微信账号发现。',
            initialized: accounts.some((row) => row.index_ready),
            needs_initialization: !accounts.some((row) => row.index_ready),
            accounts,
            manifest_accounts: manifest.accounts || [],
          }
        }
        const openable = (manifest.accounts || []).filter((row) => row.openable)
        if (openable.length === 0) {
          return {
            message: '没有通过密钥验证的可读微信账号。',
            initialized: false,
            needs_initialization: true,
            agent_message: '请告知用户没有可读账号；需要确认 root/Shizuku、微信登录和账号密钥。',
          }
        }
        const built = []
        for (const row of openable) {
          const existing = (await accountStatus()).find((item) => item.account_id === row.account_id)
            || (row.user_id === 0 ? (await accountStatus()).find((item) => item.account_id === 'default') : undefined)
          if (existing?.index_ready) continue
          built.push(await exportAndBuild(ctx, exec, row))
        }
        let voice = { ready: false, skipped: true }
        if (args.install_voice !== false) voice = await ensureVoice()
        const accounts = await accountStatus()
        const initialized = accounts.some((row) => row.index_ready)
        return {
          message: initialized ? '微信 MCP 初始化完成。' : '微信 MCP 初始化未完成。',
          initialized,
          needs_initialization: !initialized,
          built_indexes: built,
          accounts,
          voice,
          data_dir: dataDir,
          agent_message: initialized
            ? '可以让用户重载插件或直接调用 mcp__wechat__get_status 验证。'
            : '请告知用户初始化未完成，并按返回的错误或 docs/INSTALL.md 处理。',
        }
      } catch (error) {
        return {
          message: '微信 MCP 初始化失败。',
          initialized: false,
          needs_initialization: true,
          error: String(error.message || error).slice(-1000),
          agent_message: '请告知用户初始化失败；可以按 docs/INSTALL.md 手动完成，或检查手机操控/root 权限。',
        }
      }
    },
  }))
}
