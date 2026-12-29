export type SourceId = 'wechat' | 'qq'

export type Capability = 'read' | 'media' | 'export'

export type KeyStrategyKind = 'manual' | 'memory-scan' | 'hook' | 'offset'

export interface KeyStrategyInfo {
  id: string
  label: string
  kind: KeyStrategyKind
  available: boolean
  note: string
}

export interface AccountDescriptor {
  source: SourceId
  accountId: string
  rootPath: string
  databaseDir: string
  databaseFiles: string[]
}

export interface DetectResult {
  source: SourceId
  accounts: AccountDescriptor[]
  searchedPaths: string[]
  keyStrategies: KeyStrategyInfo[]
  capabilities: Capability[]
  /** Whether the chat client process (Weixin.exe / QQ.exe) is running right now. */
  clientRunning: boolean
}

export interface AutoBackupRequest {
  source: SourceId
  accountId: string
  databaseDir: string
}

export interface AutoBackupResult {
  ok: boolean
  source: SourceId
  accountId: string
  conversations: number
  messages: number
  inserted: number
  updated: number
  skipped: number
  warnings: string[]
  durationMs: number
}

export interface BackupBucket {
  conversations: number
  messages: number
}

export interface AccountBackupBucket extends BackupBucket {
  source: SourceId
  accountId: string
}

export interface BackupSummary {
  /** Totals for the whole client, every account included. */
  wechat: BackupBucket
  qq: BackupBucket
  /** Per-login totals, so switching account shows that account's own numbers. */
  accounts: AccountBackupBucket[]
}

export interface ConversationSummary {
  id: string
  source: SourceId
  accountId: string
  title: string
  /** Identity used to look up the recovered avatar (wxid / NT uid / QQ number / g:group). */
  avatarKey?: string
  /** Up to four frequent group members; their avatars form a collage when the group has no single icon. */
  memberKeys?: string[]
  messageCount: number
  lastMessageAt: number | null
}

export interface MessageRecord {
  id: string
  conversationId: string
  source: SourceId
  senderName: string
  /** Sender identity for the avatar table; empty when unknown. */
  senderKey?: string
  sentAt: number
  kind: string
  body: string
}

export interface ImportProgressEvent {
  source?: SourceId
  stage: 'detect' | 'key' | 'locate' | 'decrypt' | 'project' | 'done' | 'error'
  message: string
  current?: number
  total?: number
}

export interface DatabaseFileInfo {
  path: string
  size: number
  encrypted: boolean
  pageMultiple4096: boolean
}

export interface ProbeResult {
  root: string
  files: DatabaseFileInfo[]
  truncated: boolean
}

export interface DecryptRequest {
  db: string
  out: string
  rawKey?: string
  passphrase?: string
  source?: SourceId
}

export interface DecryptResult {
  ok: boolean
  output: string
  size: number
  /** Which SQLCipher parameter set actually opened the source database. */
  profile?: string
}

export interface TableInfo {
  name: string
  rows: number
  columns: string[]
}

export interface ColumnMapping {
  conversation: string
  sender?: string
  timestamp: string
  body: string
  messageId?: string
  kind?: string
}

export interface ImportTableRequest {
  db: string
  table: string
  source: SourceId
  accountId: string
  mapping: ColumnMapping
  limit?: number
}

export interface ImportTableResult {
  ok: boolean
  table: string
  total?: number | null
  received: number
  inserted: number
  updated?: number
  skipped?: number
  skippedReasons?: string[]
  batches: number
}

export type ExportFormat = 'csv' | 'jsonl' | 'html' | 'json' | 'txt' | 'markdown'

export interface ExportTablesRequest {
  db: string
  outDir: string
  tables?: string[]
  format: ExportFormat
}

export interface ExportResult {
  ok: boolean
  format: ExportFormat
  files: { table: string; rows: number; path: string }[]
}

export interface ExportChatsRequest {
  outDir: string
  format: ExportFormat
  /** Client and login the export belongs to; omitting them means the whole archive. */
  source?: SourceId
  accountId?: string
  /** Omit to export every conversation of that client/account. */
  conversationIds?: string[]
  /** Inclusive epoch milliseconds. */
  since?: number | null
  until?: number | null
  /**
   * Which message kinds to include (text / image / voice / video / emoji /
   * file / link / system / other). Omitted means every kind; an explicitly
   * empty array is rejected so "nothing selected" cannot silently export 0 rows.
   */
  kinds?: string[]
}

export interface ExportChatsResult {
  ok: boolean
  format: ExportFormat
  conversations: number
  messages: number
  files: { path: string; rows: number }[]
}

export interface ImportBatch {
  id: number
  source: SourceId
  accountId: string
  startedAt: number
  finishedAt: number | null
  status: 'running' | 'done' | 'error'
  messageCount: number
  error: string | null
}

export interface ClearArchiveResult {
  ok: boolean
  removed: string[]
  /** Set when only one client's backup was cleared. */
  source?: SourceId
}

export interface RecoverKeyRequest {
  db: string
  /** Optional image name (e.g. Weixin.exe) or pid to pin the process scanned. */
  process?: string
  source?: SourceId
}

export interface RecoverKeyResult {
  ok: boolean
  /** Hex key literal, already validated against the database. */
  key?: string
  strategy?: string
  profile?: string
  process?: { pid: number; name: string }
  candidates?: number
  scannedMb?: number
  reason?: string
  targets?: { pid: number; name: string }[]
}

export interface WorkbenchApi {
  detect(source: SourceId, rootPath?: string): Promise<DetectResult>
  probe(root: string): Promise<ProbeResult>
  autoBackup(request: AutoBackupRequest): Promise<AutoBackupResult>
  backupSummary(): Promise<BackupSummary>
  decrypt(request: DecryptRequest): Promise<DecryptResult>
  recoverKey(request: RecoverKeyRequest): Promise<RecoverKeyResult>
  tables(db: string): Promise<{ ok: boolean; tables: TableInfo[] }>
  importTable(request: ImportTableRequest): Promise<ImportTableResult>
  exportTables(request: ExportTablesRequest): Promise<ExportResult>
  pickDirectory(): Promise<string | null>
  pickSavePath(defaultName: string): Promise<string | null>
  listConversations(source?: SourceId, accountId?: string): Promise<ConversationSummary[]>
  /** Recovered avatars as data URLs, keyed by the avatar key / sender key. */
  avatars(
    source?: SourceId,
    accountId?: string,
    keys?: string[]
  ): Promise<Record<string, string>>
  listMessages(conversationId: string): Promise<MessageRecord[]>
  searchMessages(query: string, source?: SourceId, accountId?: string): Promise<MessageRecord[]>
  exportArchive(outDir: string, format: ExportFormat): Promise<ExportResult>
  exportChats(request: ExportChatsRequest): Promise<ExportChatsResult>
  listBatches(): Promise<ImportBatch[]>
  clearArchive(source?: SourceId, accountId?: string): Promise<ClearArchiveResult>
  cancel(): Promise<void>
  onImportProgress(listener: (event: ImportProgressEvent) => void): () => void
}

export const IPC = {
  detect: 'adapter:detect',
  probe: 'adapter:probe',
  autoBackup: 'adapter:autoBackup',
  backupSummary: 'archive:backupSummary',
  decrypt: 'adapter:decrypt',
  recoverKey: 'adapter:recoverKey',
  tables: 'adapter:tables',
  importTable: 'archive:importTable',
  exportTables: 'adapter:exportTables',
  pickDirectory: 'dialog:pickDirectory',
  pickSavePath: 'dialog:pickSavePath',
  listConversations: 'archive:listConversations',
  avatars: 'archive:avatars',
  listMessages: 'archive:listMessages',
  searchMessages: 'archive:searchMessages',
  exportArchive: 'archive:export',
  exportChats: 'archive:exportChats',
  listBatches: 'archive:listBatches',
  clearArchive: 'archive:clear',
  cancel: 'sidecar:cancel',
  importProgress: 'adapter:event:progress'
} as const
