import { join } from 'node:path'
import { app } from 'electron'
import type {
  AutoBackupRequest,
  AutoBackupResult,
  BackupSummary,
  ClearArchiveResult,
  ConversationSummary,
  ExportChatsRequest,
  ExportChatsResult,
  ExportFormat,
  ExportResult,
  ImportBatch,
  ImportTableRequest,
  ImportTableResult,
  MessageRecord,
  SourceId
} from '../../shared/ipc'
import { LONG_TIMEOUT_MS, sidecar } from '../sidecar/client'

/** Fixed location under userData; never derived from renderer input. */
function archivePath(): string {
  return join(app.getPath('userData'), 'archive', 'workbench.db')
}

function cachePath(): string {
  return join(app.getPath('userData'), 'cache')
}

export async function autoBackup(request: AutoBackupRequest): Promise<AutoBackupResult> {
  return sidecar.request<AutoBackupResult>(
    'auto_import',
    {
      archive: archivePath(),
      cacheDir: cachePath(),
      source: request.source,
      accountId: request.accountId,
      databaseDir: request.databaseDir
    },
    LONG_TIMEOUT_MS
  )
}

export async function backupSummary(): Promise<BackupSummary> {
  const summary: BackupSummary = {
    wechat: { conversations: 0, messages: 0 },
    qq: { conversations: 0, messages: 0 },
    accounts: []
  }
  try {
    const payload = await sidecar.request<{ conversations: ConversationSummary[] }>(
      'archive_conversations',
      { archive: archivePath() }
    )
    const perAccount = new Map<string, { source: SourceId; accountId: string; conversations: number; messages: number }>()
    for (const conversation of payload.conversations) {
      const bucket = summary[conversation.source]
      if (!bucket) continue
      bucket.conversations += 1
      bucket.messages += conversation.messageCount
      const key = `${conversation.source}:${conversation.accountId}`
      const entry = perAccount.get(key) ?? {
        source: conversation.source,
        accountId: conversation.accountId,
        conversations: 0,
        messages: 0
      }
      entry.conversations += 1
      entry.messages += conversation.messageCount
      perAccount.set(key, entry)
    }
    summary.accounts = [...perAccount.values()]
  } catch {
    // No archive yet is the normal first-run state.
  }
  return summary
}

interface ConversationPayload {
  conversations: ConversationSummary[]
}

interface MessagePayload {
  messages: MessageRecord[]
}

interface BatchPayload {
  batches: ImportBatch[]
}

export async function listConversations(
  source?: SourceId,
  accountId?: string
): Promise<ConversationSummary[]> {
  const payload = await sidecar.request<ConversationPayload>('archive_conversations', {
    archive: archivePath(),
    source,
    accountId
  })
  return payload.conversations
}

export async function avatars(
  source?: SourceId,
  accountId?: string,
  keys: string[] = []
): Promise<Record<string, string>> {
  const wanted = [...new Set(keys.filter((key) => typeof key === 'string' && key))].slice(0, 900)
  if (wanted.length === 0) return {}
  const payload = await sidecar.request<{ avatars: Record<string, string> }>('archive_avatars', {
    archive: archivePath(),
    source,
    accountId,
    keys: wanted
  })
  return payload.avatars ?? {}
}

export async function listMessages(conversationId: string): Promise<MessageRecord[]> {
  const payload = await sidecar.request<MessagePayload>('archive_messages', {
    archive: archivePath(),
    conversationId
  })
  return payload.messages
}

export async function searchMessages(
  query: string,
  source?: SourceId,
  accountId?: string
): Promise<MessageRecord[]> {
  const payload = await sidecar.request<MessagePayload>('archive_search', {
    archive: archivePath(),
    query: query.slice(0, 200),
    source,
    accountId
  })
  return payload.messages
}

export async function listBatches(): Promise<ImportBatch[]> {
  const payload = await sidecar.request<BatchPayload>('archive_batches', {
    archive: archivePath(),
    limit: 20
  })
  return payload.batches
}

export async function exportArchive(
  outDir: string,
  format: ExportFormat
): Promise<ExportResult> {
  return sidecar.request<ExportResult>(
    'export',
    {
      db: archivePath(),
      // raw_events keeps the original payload, so exporting it preserves data
      // that the projection may have dropped.
      tables: ['conversations', 'messages', 'raw_events'],
      fmt: format
    },
    LONG_TIMEOUT_MS
  )
}

export async function exportChats(request: ExportChatsRequest): Promise<ExportChatsResult> {
  return sidecar.request<ExportChatsResult>(
    'export_chats',
    {
      archive: archivePath(),
      outDir: request.outDir,
      format: request.format,
      source: request.source,
      accountId: request.accountId,
      conversationIds: request.conversationIds,
      since: request.since ?? null,
      until: request.until ?? null,
      kinds: request.kinds
    },
    LONG_TIMEOUT_MS
  )
}

export async function importTable(
  request: ImportTableRequest,
  timeoutMs = LONG_TIMEOUT_MS
): Promise<ImportTableResult> {
  // The archive path is placed after the spread on purpose: a renderer-supplied
  // `archive` field must not be able to redirect writes to another file.
  return sidecar.request<ImportTableResult>(
    'import_table',
    {
      ...request,
      archive: archivePath()
    },
    timeoutMs
  )
}

export async function clearArchive(
  source?: SourceId,
  accountId?: string
): Promise<ClearArchiveResult> {
  return sidecar.request<ClearArchiveResult>('archive_clear', {
    archive: archivePath(),
    ...(source ? { source } : {}),
    ...(accountId ? { accountId } : {})
  })
}
