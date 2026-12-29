import { execFile } from 'node:child_process'
import { readdir, readFile, stat } from 'node:fs/promises'
import type { Dirent } from 'node:fs'
import { join, resolve, dirname, basename } from 'node:path'
import { homedir } from 'node:os'
import type {
  AccountDescriptor,
  Capability,
  DetectResult,
  KeyStrategyInfo,
  SourceId
} from '../../shared/ipc'

const MAX_DEPTH = 4
const MAX_DATABASE_FILES = 400
/** Probed only when the standard locations found nothing; see `otherDriveRoots`. */
const FALLBACK_DRIVES = ['D:', 'E:', 'F:']

let documentsCache: string[] | null = null

/** Console tools print in the ANSI/OEM code page, not necessarily UTF-8. */
function decodeConsole(buffer: Buffer): string {
  const text = buffer.toString('utf8').replace(/^\uFEFF/, '')
  if (!text.includes('\uFFFD')) return text
  try {
    return new TextDecoder('gbk').decode(buffer)
  } catch {
    return text
  }
}

function expandEnvironment(value: string): string {
  return value.replace(/%([^%]+)%/g, (whole, name) => process.env[name] ?? whole)
}

function queryRegistry(args: string[]): Promise<Buffer | null> {
  return new Promise((settle) => {
    execFile(
      'reg',
      args,
      { encoding: null, windowsHide: true, timeout: 4000 },
      (error, stdout) => settle(error ? null : stdout)
    )
  })
}

/**
 * "Documents" is a Windows known folder, not necessarily `%USERPROFILE%\Documents`.
 * Enabling OneDrive's "back up my folders" moves it to `OneDrive\文档` (a
 * localized name on Chinese systems), and plenty of people move it to another
 * drive. WeChat and QQ ask Windows for that folder, so a hard-coded path makes
 * every account disappear on exactly those computers. The registry value is the
 * authority; the literal candidates cover machines where `reg.exe` is blocked.
 */
async function documentsDirs(): Promise<string[]> {
  if (documentsCache) return documentsCache
  const home = homedir()
  const found: string[] = []
  if (process.platform === 'win32') {
    const raw = await queryRegistry([
      'query',
      'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders',
      '/v',
      'Personal'
    ])
    const match = raw ? decodeConsole(raw).match(/Personal\s+REG_[A-Z_]+\s+(.+?)\s*$/m) : null
    if (match) found.push(expandEnvironment(match[1].trim()))
  }
  found.push(join(home, 'Documents'), join(home, '文档'))
  // "OneDrive", "OneDrive - Contoso" and localized "OneDrive - 个人" all exist.
  for (const entry of await readDirectory(home)) {
    if (!entry.isDirectory() || !entry.name.toLowerCase().startsWith('onedrive')) continue
    found.push(join(home, entry.name, 'Documents'), join(home, entry.name, '文档'))
  }
  documentsCache = [...new Set(found)]
  return documentsCache
}

/**
 * WeChat 4.x records the real data root in `%APPDATA%\Tencent\xwechat\config\*.ini`
 * (a bare `D:\微信` on this project's test machines, a `key=path` line on some
 * builds). When the user moved the folder, `Documents\xwechat_files` does not
 * exist at all — this file is what makes "logged in but no account found" go away.
 */
async function wechatConfiguredRoots(): Promise<string[]> {
  const appData = process.env.APPDATA ?? join(homedir(), 'AppData', 'Roaming')
  const configDir = join(appData, 'Tencent', 'xwechat', 'config')
  const roots: string[] = []
  for (const entry of await readDirectory(configDir)) {
    if (!entry.isFile() || !entry.name.toLowerCase().endsWith('.ini')) continue
    try {
      const buffer = await readFile(join(configDir, entry.name))
      // UTF-16 with BOM, UTF-8, or ANSI/GBK — only the drive path inside matters.
      const text =
        buffer.length > 1 && buffer[0] === 0xff && buffer[1] === 0xfe
          ? buffer.toString('utf16le').replace(/^\uFEFF/, '')
          : decodeConsole(buffer)
      const match = text.match(/[A-Za-z]:[\\/][^"\r\n]*/)
      if (!match) continue
      const base = resolve(match[0].trim().replace(/[\\/]+$/, ''))
      // The value may point at the data root or already at `xwechat_files`;
      // walking the parent as well would report every account twice.
      const nested = join(base, 'xwechat_files')
      if (await directoryExists(nested)) roots.push(nested)
      else if (await directoryExists(base)) roots.push(base)
    } catch {
      // Unreadable or disappearing config files are simply skipped.
    }
  }
  return roots
}

export async function defaultRoots(source: SourceId): Promise<string[]> {
  const documents = await documentsDirs()
  if (source === 'wechat') {
    const roots: string[] = [...(await wechatConfiguredRoots())]
    for (const dir of documents) {
      roots.push(join(dir, 'xwechat_files'), join(dir, 'WeChat Files'))
    }
    return [...new Set(roots)]
  }
  return [...new Set(documents.map((dir) => join(dir, 'Tencent Files')))]
}

/**
 * Both clients let the user pick a storage folder, and QQ records it nowhere we
 * can read reliably. When the standard locations come up empty, look at the
 * usual top-level folders of the other fixed drives — that covers "C: is small,
 * everything lives on D:" without walking whole volumes.
 */
async function otherDriveRoots(source: SourceId): Promise<string[]> {
  if (process.platform !== 'win32') return []
  const names =
    source === 'wechat'
      ? ['xwechat_files', join('Documents', 'xwechat_files')]
      : ['Tencent Files', join('Documents', 'Tencent Files')]
  const roots: string[] = []
  for (const drive of FALLBACK_DRIVES) {
    for (const name of names) {
      const candidate = join(`${drive}\\`, name)
      if (await directoryExists(candidate)) roots.push(candidate)
    }
  }
  return roots
}

function markerFor(source: SourceId): string {
  return source === 'wechat' ? 'db_storage' : 'nt_db'
}

async function directoryExists(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isDirectory()
  } catch {
    return false
  }
}

async function readDirectory(path: string): Promise<Dirent[]> {
  try {
    return await readdir(path, { withFileTypes: true })
  } catch {
    return []
  }
}

/**
 * Breadth-limited directory walk. Everything is async because `Documents` is
 * frequently redirected to OneDrive or a network share, where synchronous
 * `readdirSync` blocks the main process for seconds at startup.
 */
async function walk(
  root: string,
  depth: number,
  visit: (dir: string) => Promise<boolean | void>
): Promise<void> {
  if (depth > MAX_DEPTH || !(await directoryExists(root))) return
  for (const entry of await readDirectory(root)) {
    if (!entry.isDirectory() || entry.isSymbolicLink()) continue
    const dir = join(root, entry.name)
    if ((await visit(dir)) === true) continue
    await walk(dir, depth + 1, visit)
  }
}

async function collectDatabases(current: string, found: string[]): Promise<void> {
  if (found.length >= MAX_DATABASE_FILES) return
  for (const entry of await readDirectory(current)) {
    if (found.length >= MAX_DATABASE_FILES) break
    if (!entry.isFile() || !entry.name.toLowerCase().endsWith('.db')) continue
    const full = join(current, entry.name)
    try {
      if ((await stat(full)).size > 4096) found.push(full)
    } catch {
      // Ignore files that disappear while scanning.
    }
  }
}

async function listDatabases(dir: string): Promise<string[]> {
  const found: string[] = []
  await collectDatabases(dir, found)
  await walk(dir, 0, async (current) => {
    await collectDatabases(current, found)
    return found.length >= MAX_DATABASE_FILES
  })
  return found.sort()
}

async function findAccounts(source: SourceId, root: string): Promise<AccountDescriptor[]> {
  const marker = markerFor(source)
  const accounts: AccountDescriptor[] = []
  if (!(await directoryExists(root))) return accounts

  const inspect = async (dir: string): Promise<boolean> => {
    const candidates =
      source === 'wechat'
        ? [join(dir, 'db_storage')]
        : [join(dir, 'nt_qq', 'nt_db'), join(dir, 'nt_db')]
    if (basename(dir).toLowerCase() === marker) candidates.unshift(dir)
    let databaseDir = ''
    for (const candidate of candidates) {
      if (await directoryExists(candidate)) {
        databaseDir = candidate
        break
      }
    }
    if (!databaseDir) return false

    const databaseFiles = await listDatabases(databaseDir)
    if (databaseFiles.length === 0) return false
    if (
      source === 'qq' &&
      !databaseFiles.some((file) => basename(file).toLowerCase() === 'nt_msg.db')
    ) {
      return false
    }

    let accountRoot = dir
    if (basename(accountRoot).toLowerCase() === marker) accountRoot = dirname(accountRoot)
    if (source === 'qq' && basename(accountRoot).toLowerCase() === 'nt_qq') {
      accountRoot = dirname(accountRoot)
    }
    accounts.push({
      source,
      accountId: basename(accountRoot),
      rootPath: accountRoot,
      databaseDir,
      databaseFiles
    })
    return true
  }

  if (await inspect(root)) return accounts
  await walk(root, 0, (dir) => inspect(dir))
  return accounts
}

export function keyStrategies(source: SourceId): KeyStrategyInfo[] {
  if (source === 'wechat') {
    return [
      {
        id: 'wechat-manual',
        label: '手动导入密钥',
        kind: 'manual',
        available: true,
        note: '粘贴已有的数据库密钥，最可靠的兜底方式。'
      },
      {
        id: 'wechat-memory-scan',
        label: '内存只读扫描',
        kind: 'memory-scan',
        available: true,
        note: '只读扫描微信进程的已提交内存，取到候选密钥后当场验证；4.2 起密钥不再以 x\'<hex>\' 形式驻留，成功率取决于版本。'
      },
      {
        id: 'wechat-login-hook',
        label: '登录窗口捕获',
        kind: 'hook',
        available: false,
        note: '需要重启微信客户端并在开库瞬间捕获口令，尚未启用。'
      }
    ]
  }
  return [
    {
      id: 'qq-manual',
      label: '手动导入密钥',
      kind: 'manual',
      available: true,
      note: '粘贴已有的 nt_msg.db 口令（16 字节，也可填 32 位十六进制）。'
    },
    {
      id: 'qq-memory-scan',
      label: '内存只读扫描',
      kind: 'memory-scan',
      available: true,
      note: '只读扫描 QQ.exe 内存中的 16 字节密钥并验证；未命中时请手动粘贴。'
    }
  ]
}

/** Media extraction is not implemented yet, so it is not advertised. */
export function capabilities(_source: SourceId): Capability[] {
  return ['read', 'export']
}

export async function detectAccounts(
  source: SourceId,
  rootPath?: string
): Promise<DetectResult> {
  const roots = rootPath ? [resolve(rootPath)] : await defaultRoots(source)
  const searched = [...roots]
  const accounts: AccountDescriptor[] = []
  for (const root of roots) {
    accounts.push(...(await findAccounts(source, root)))
  }
  if (accounts.length === 0 && !rootPath) {
    // Nothing in the default places: the client may have been told to keep its
    // data on another drive. Probing three drive roots is cheap and only
    // happens on the slow path, where the alternative is "no account found".
    for (const root of await otherDriveRoots(source)) {
      if (searched.includes(root)) continue
      searched.push(root)
      accounts.push(...(await findAccounts(source, root)))
    }
  }
  return {
    source,
    // Overlapping roots (a OneDrive Documents that contains the old one, a
    // configured root inside a default root) would otherwise list the same
    // login twice in the account picker.
    accounts: dedupeAccounts(accounts),
    searchedPaths: searched,
    keyStrategies: keyStrategies(source),
    capabilities: capabilities(source),
    clientRunning: false
  }
}

function dedupeAccounts(accounts: AccountDescriptor[]): AccountDescriptor[] {
  const seen = new Set<string>()
  const unique: AccountDescriptor[] = []
  for (const account of accounts) {
    const identity = `${account.rootPath}|${account.databaseDir}`.toLowerCase()
    if (seen.has(identity)) continue
    seen.add(identity)
    unique.push(account)
  }
  return unique
}
