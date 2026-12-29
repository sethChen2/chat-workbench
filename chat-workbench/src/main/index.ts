import { join, resolve, sep } from 'node:path'
import { app, shell, BrowserWindow, ipcMain, dialog, screen, session } from 'electron'
import { electronApp, optimizer } from '@electron-toolkit/utils'
import {
  IPC,
  type AutoBackupRequest,
  type DecryptRequest,
  type DecryptResult,
  type ExportChatsRequest,
  type ExportFormat,
  type ExportResult,
  type ExportTablesRequest,
  type ImportBatch,
  type ImportTableRequest,
  type RecoverKeyRequest,
  type RecoverKeyResult,
  type SourceId
} from '../shared/ipc'
import { detectAccounts } from './adapters/discovery'
import {
  autoBackup,
  avatars,
  backupSummary,
  clearArchive,
  exportArchive,
  exportChats,
  importTable,
  listBatches,
  listConversations,
  listMessages,
  searchMessages
} from './archive/client'
import { LONG_TIMEOUT_MS, sidecar } from './sidecar/client'

const approvedDirectories = new Set<string>()
const detectedDirectories = new Set<string>()
const approvedOutputs = new Set<string>()
const readableDatabases = new Set<string>()

const SOURCES: readonly SourceId[] = ['wechat', 'qq']

function normalizePath(path: string): string {
  const absolute = resolve(path)
  return process.platform === 'win32' ? absolute.toLowerCase() : absolute
}

function isInside(candidate: string, root: string): boolean {
  const target = normalizePath(candidate)
  const base = normalizePath(root)
  return target === base || target.startsWith(base.endsWith(sep) ? base : base + sep)
}

function requireApprovedDirectory(path: string): void {
  if (![...approvedDirectories].some((root) => isInside(path, root))) {
    throw new Error('请通过系统目录选择器授权目录。')
  }
}

/**
 * Decryption may only read a database discovered by our own scan or sitting under
 * a directory the user picked. Checking only the output path let a compromised
 * renderer point the sidecar at arbitrary files.
 */
function requireAuthorizedSourceDatabase(path: string): void {
  const allowed = [...approvedDirectories, ...detectedDirectories]
  if (!allowed.some((root) => isInside(path, root))) {
    throw new Error('只能读取本机检测到或通过目录选择器授权的数据库。')
  }
}

function requireReadableDatabase(path: string): void {
  if (!readableDatabases.has(normalizePath(path))) {
    throw new Error('只能读取本程序本次会话解密产生的明文库。')
  }
}

function asSource(value: unknown): SourceId | undefined {
  if (value === undefined || value === null) return undefined
  if (typeof value === 'string' && (SOURCES as readonly string[]).includes(value)) {
    return value as SourceId
  }
  throw new Error('未知数据源。')
}

function asString(value: unknown, field: string): string {
  if (typeof value !== 'string' || !value) throw new Error(`参数无效: ${field}`)
  return value
}

/**
 * A login identity: a QQ uin or a WeChat wxid. Every read and export can be
 * narrowed to one of them, so it is validated as an opaque, injection-free token.
 */
function asAccountId(value: unknown): string | undefined {
  if (value === undefined || value === null || value === '') return undefined
  if (typeof value !== 'string' || !/^[\w.-]{1,64}$/.test(value)) {
    throw new Error('参数无效: accountId')
  }
  return value
}

function createWindow(): BrowserWindow {
  // A 1366×768 laptop at 125% scaling has roughly 1093×576 usable pixels: a
  // fixed 1180×800 window with a 640px minimum height would put its own bottom
  // behind the taskbar with no way to reach it. Fit the work area instead.
  const area = screen.getPrimaryDisplay().workAreaSize
  const mainWindow = new BrowserWindow({
    width: Math.min(1180, Math.max(900, area.width - 40)),
    height: Math.min(800, Math.max(520, area.height - 40)),
    minWidth: 900,
    minHeight: 520,
    show: false,
    autoHideMenuBar: true,
    backgroundColor: '#0b0e14',
    webPreferences: {
      preload: join(__dirname, '../preload/index.mjs'),
      sandbox: false,
      contextIsolation: true,
      nodeIntegration: false,
      webviewTag: false
    }
  })

  mainWindow.on('ready-to-show', () => mainWindow.show())

  // The renderer is one local page; it may neither navigate away nor open extra
  // windows. External HTTPS links are handed to the user's browser instead.
  mainWindow.webContents.setWindowOpenHandler((details) => {
    try {
      if (new URL(details.url).protocol === 'https:') void shell.openExternal(details.url)
    } catch {
      // Invalid and non-HTTPS URLs are not passed to the OS handler.
    }
    return { action: 'deny' }
  })
  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (url !== mainWindow.webContents.getURL()) event.preventDefault()
  })

  if (!app.getAppPath().toLowerCase().endsWith('.asar') && process.env.ELECTRON_RENDERER_URL) {
    mainWindow.loadURL(process.env.ELECTRON_RENDERER_URL)
  } else {
    mainWindow.loadFile(join(__dirname, '../renderer/index.html'))
  }
  return mainWindow
}

function registerIpc(): void {
  ipcMain.handle(IPC.detect, async (_event, source: unknown, rootPath?: unknown) => {
    const id = asSource(source)
    if (!id) throw new Error('缺少数据源。')
    const root = rootPath === undefined || rootPath === null ? undefined : asString(rootPath, 'rootPath')
    if (root) requireApprovedDirectory(root)
    const result = await detectAccounts(id, root)
    for (const account of result.accounts) {
      detectedDirectories.add(normalizePath(account.databaseDir))
    }
    try {
      const status = await sidecar.request<{ running: boolean }>('client_status', { source: id })
      result.clientRunning = Boolean(status.running)
    } catch {
      result.clientRunning = false
    }
    return result
  })

  ipcMain.handle(IPC.autoBackup, async (_event, request: AutoBackupRequest) => {
    if (!request || typeof request !== 'object') throw new Error('参数无效: autoBackup')
    const source = asSource(request.source)
    if (!source) throw new Error('缺少数据源。')
    const accountId = asString(request.accountId, 'accountId')
    const databaseDir = asString(request.databaseDir, 'databaseDir')
    // The directory must have come from our own scan (or a directory the user
    // picked through the system dialog). The renderer cannot point us at
    // arbitrary paths.
    requireAuthorizedSourceDatabase(databaseDir)
    return autoBackup({ source, accountId, databaseDir })
  })

  ipcMain.handle(IPC.backupSummary, () => backupSummary())

  ipcMain.handle(IPC.pickDirectory, async () => {
    const result = await dialog.showOpenDialog({ properties: ['openDirectory'] })
    if (result.canceled) return null
    const directory = result.filePaths[0]
    approvedDirectories.add(normalizePath(directory))
    return directory
  })

  ipcMain.handle(IPC.probe, (_event, root: unknown) => {
    const directory = asString(root, 'root')
    requireApprovedDirectory(directory)
    return sidecar.request('probe', { root: directory })
  })

  ipcMain.handle(IPC.decrypt, async (_event, request: DecryptRequest) => {
    if (!request || typeof request !== 'object') throw new Error('参数无效: decrypt')
    requireAuthorizedSourceDatabase(asString(request.db, 'db'))
    const output = normalizePath(asString(request.out, 'out'))
    if (!approvedOutputs.has(output)) {
      throw new Error('请通过“选择输出位置”授权明文库保存路径。')
    }
    const result = await sidecar.request<DecryptResult>(
      'decrypt',
      {
        db: request.db,
        out: request.out,
        raw_key: typeof request.rawKey === 'string' ? request.rawKey : undefined,
        passphrase: typeof request.passphrase === 'string' ? request.passphrase : undefined,
        source: asSource(request.source)
      },
      LONG_TIMEOUT_MS
    )
    approvedOutputs.delete(output)
    readableDatabases.add(normalizePath(result.output))
    return result
  })

  ipcMain.handle(IPC.recoverKey, (_event, request: RecoverKeyRequest) => {
    if (!request || typeof request !== 'object') throw new Error('参数无效: recoverKey')
    const database = asString(request.db, 'db')
    // Same authorization gate as decrypt: only databases we detected or the
    // user picked through a dialog may be opened, even read-only.
    requireAuthorizedSourceDatabase(database)
    return sidecar.request<RecoverKeyResult>(
      'recover_key',
      {
        db: database,
        process: typeof request.process === 'string' ? request.process.slice(0, 120) : undefined,
        source: asSource(request.source)
      },
      LONG_TIMEOUT_MS
    )
  })

  ipcMain.handle(IPC.tables, (_event, db: unknown) => {
    const database = asString(db, 'db')
    requireReadableDatabase(database)
    return sidecar.request('tables', { db: database }, LONG_TIMEOUT_MS)
  })

  ipcMain.handle(IPC.importTable, (_event, request: ImportTableRequest) => {
    if (!request || typeof request !== 'object') throw new Error('参数无效: importTable')
    const database = asString(request.db, 'db')
    requireReadableDatabase(database)
    const source = asSource(request.source)
    if (!source) throw new Error('缺少数据源。')
    const mapping = request.mapping ?? ({} as ImportTableRequest['mapping'])
    // Rebuild the payload field by field. Spreading the renderer object last let
    // a caller override the archive path and write SQLite files anywhere.
    return importTable(
      {
        db: database,
        table: asString(request.table, 'table'),
        source,
        accountId: asString(request.accountId, 'accountId'),
        mapping: {
          conversation: String(mapping.conversation ?? ''),
          sender: mapping.sender ? String(mapping.sender) : undefined,
          timestamp: String(mapping.timestamp ?? ''),
          body: String(mapping.body ?? ''),
          messageId: mapping.messageId ? String(mapping.messageId) : undefined,
          kind: mapping.kind ? String(mapping.kind) : undefined
        },
        limit: typeof request.limit === 'number' ? request.limit : undefined
      },
      LONG_TIMEOUT_MS
    )
  })

  ipcMain.handle(IPC.exportTables, (_event, request: ExportTablesRequest) => {
    if (!request || typeof request !== 'object') throw new Error('参数无效: exportTables')
    const database = asString(request.db, 'db')
    requireReadableDatabase(database)
    requireApprovedDirectory(asString(request.outDir, 'outDir'))
    const tables = Array.isArray(request.tables)
      ? request.tables.filter((table): table is string => typeof table === 'string')
      : undefined
    return sidecar.request<ExportResult>(
      'export',
      { db: database, out_dir: request.outDir, tables, fmt: String(request.format) },
      LONG_TIMEOUT_MS
    )
  })

  ipcMain.handle(IPC.pickSavePath, async (_event, defaultName: unknown) => {
    const result = await dialog.showSaveDialog({
      defaultPath: typeof defaultName === 'string' ? defaultName : undefined,
      filters: [{ name: 'SQLite 数据库', extensions: ['db'] }]
    })
    if (result.canceled) return null
    approvedOutputs.add(normalizePath(result.filePath))
    return result.filePath
  })

  ipcMain.handle(IPC.listConversations, (_event, source?: unknown, accountId?: unknown) =>
    listConversations(asSource(source), asAccountId(accountId))
  )
  ipcMain.handle(IPC.avatars, (_event, source?: unknown, accountId?: unknown, keys?: unknown) => {
    const wanted = Array.isArray(keys)
      ? keys
          .filter((key): key is string => typeof key === 'string' && key.length > 0 && key.length <= 200)
          .slice(0, 900)
      : []
    return avatars(asSource(source), asAccountId(accountId), wanted)
  })
  ipcMain.handle(IPC.listMessages, (_event, conversationId: unknown) =>
    listMessages(asString(conversationId, 'conversationId'))
  )
  ipcMain.handle(IPC.searchMessages, (_event, query: unknown, source?: unknown, accountId?: unknown) =>
    searchMessages(asString(query, 'query'), asSource(source), asAccountId(accountId))
  )
  ipcMain.handle(IPC.exportArchive, (_event, outDir: unknown, format: unknown) => {
    const directory = asString(outDir, 'outDir')
    requireApprovedDirectory(directory)
    return exportArchive(directory, String(format) as ExportFormat)
  })

  ipcMain.handle(IPC.exportChats, (_event, request: ExportChatsRequest) => {
    if (!request || typeof request !== 'object') throw new Error('参数无效: exportChats')
    const directory = asString(request.outDir, 'outDir')
    requireApprovedDirectory(directory)
    const format = asString(request.format, 'format')
    const allowed: readonly string[] = ['html', 'csv', 'json', 'jsonl', 'txt', 'markdown']
    if (!allowed.includes(format)) throw new Error('不支持的导出格式。')
    const conversationIds = Array.isArray(request.conversationIds)
      ? request.conversationIds
          .filter((id): id is string => typeof id === 'string' && /^\d{1,12}$/.test(id))
          .slice(0, 500)
      : undefined
    const since = typeof request.since === 'number' && Number.isFinite(request.since) ? request.since : null
    const until = typeof request.until === 'number' && Number.isFinite(request.until) ? request.until : null
    const kindAllowList = ['text', 'image', 'voice', 'video', 'emoji', 'file', 'link', 'system', 'other']
    const kinds = Array.isArray(request.kinds)
      ? request.kinds.filter(
          (kind): kind is string => typeof kind === 'string' && kindAllowList.includes(kind)
        )
      : undefined
    return exportChats({
      outDir: directory,
      format: format as ExportFormat,
      source: asSource(request.source),
      accountId: asAccountId(request.accountId),
      conversationIds,
      since,
      until,
      kinds
    })
  })

  ipcMain.handle(IPC.listBatches, (_event): Promise<ImportBatch[]> => listBatches())

  ipcMain.handle(IPC.clearArchive, async (event, source?: unknown, accountId?: unknown) => {
    const wanted = asSource(source)
    const account = asAccountId(accountId)
    const client = wanted === 'wechat' ? '微信' : wanted === 'qq' ? 'QQ' : ''
    const who = client && account ? `${client}账号 ${account} ` : client
    const window = BrowserWindow.fromWebContents(event.sender)
    const options = {
      type: 'warning' as const,
      buttons: ['取消', '清空备份'],
      defaultId: 0,
      cancelId: 0,
      title: who ? `清空${who}备份` : '清空备份',
      message: who ? `确定要清空已经备份的${who}聊天记录吗？` : '确定要清空已经备份的聊天记录吗？',
      detail: who
        ? `只会删除软件里保存的${who}备份，同一边的其他账号、另一边的备份和${client}里的原始聊天都不受影响。以后随时可以重新“一键备份”。`
        : '这只会删除软件里保存的聊天备份，不会动你微信或 QQ 里的原始聊天。清空后需要重新点“一键备份”才能再查看。'
    }
    const { response } = window
      ? await dialog.showMessageBox(window, options)
      : await dialog.showMessageBox(options)
    if (response !== 1) return { ok: false, removed: [] }
    return clearArchive(wanted, account)
  })

  ipcMain.handle(IPC.cancel, () => {
    sidecar.cancel()
  })
}

const gotLock = app.requestSingleInstanceLock()
if (!gotLock) {
  // Two instances writing the same archive collide on SQLite locks.
  app.quit()
} else {
  app.on('second-instance', () => {
    const [window] = BrowserWindow.getAllWindows()
    if (window) {
      if (window.isMinimized()) window.restore()
      window.focus()
    }
  })

  app.whenReady().then(() => {
    electronApp.setAppUserModelId('dev.chatworkbench.app')

    session.defaultSession.setPermissionRequestHandler((_contents, _permission, callback) => {
      callback(false)
    })

    app.on('browser-window-created', (_, window) => {
      optimizer.watchWindowShortcuts(window)
    })

    sidecar.onProgress((event) => {
      for (const window of BrowserWindow.getAllWindows()) {
        window.webContents.send(IPC.importProgress, event)
      }
    })

    registerIpc()
    createWindow()

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) createWindow()
    })
  })

  app.on('will-quit', () => sidecar.dispose())

  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') app.quit()
  })
}
