import { contextBridge, ipcRenderer } from 'electron'
import {
  IPC,
  type AutoBackupRequest,
  type DecryptRequest,
  type ExportChatsRequest,
  type ExportFormat,
  type ExportTablesRequest,
  type ImportProgressEvent,
  type ImportTableRequest,
  type RecoverKeyRequest,
  type SourceId,
  type WorkbenchApi
} from '../shared/ipc'

const api: WorkbenchApi = {
  detect: (source: SourceId, rootPath?: string) => ipcRenderer.invoke(IPC.detect, source, rootPath),
  probe: (root: string) => ipcRenderer.invoke(IPC.probe, root),
  autoBackup: (request: AutoBackupRequest) => ipcRenderer.invoke(IPC.autoBackup, request),
  backupSummary: () => ipcRenderer.invoke(IPC.backupSummary),
  decrypt: (request: DecryptRequest) => ipcRenderer.invoke(IPC.decrypt, request),
  recoverKey: (request: RecoverKeyRequest) => ipcRenderer.invoke(IPC.recoverKey, request),
  tables: (db: string) => ipcRenderer.invoke(IPC.tables, db),
  importTable: (request: ImportTableRequest) => ipcRenderer.invoke(IPC.importTable, request),
  exportTables: (request: ExportTablesRequest) => ipcRenderer.invoke(IPC.exportTables, request),
  pickDirectory: () => ipcRenderer.invoke(IPC.pickDirectory),
  pickSavePath: (defaultName: string) => ipcRenderer.invoke(IPC.pickSavePath, defaultName),
  listConversations: (source?: SourceId, accountId?: string) =>
    ipcRenderer.invoke(IPC.listConversations, source, accountId),
  avatars: (source?: SourceId, accountId?: string, keys?: string[]) =>
    ipcRenderer.invoke(IPC.avatars, source, accountId, keys),
  listMessages: (conversationId: string) => ipcRenderer.invoke(IPC.listMessages, conversationId),
  searchMessages: (query: string, source?: SourceId, accountId?: string) =>
    ipcRenderer.invoke(IPC.searchMessages, query, source, accountId),
  exportArchive: (outDir: string, format: ExportFormat) =>
    ipcRenderer.invoke(IPC.exportArchive, outDir, format),
  exportChats: (request: ExportChatsRequest) => ipcRenderer.invoke(IPC.exportChats, request),
  listBatches: () => ipcRenderer.invoke(IPC.listBatches),
  clearArchive: (source?: SourceId, accountId?: string) =>
    ipcRenderer.invoke(IPC.clearArchive, source, accountId),
  cancel: () => ipcRenderer.invoke(IPC.cancel),
  onImportProgress: (listener: (event: ImportProgressEvent) => void) => {
    const handler = (_event: Electron.IpcRendererEvent, payload: ImportProgressEvent): void =>
      listener(payload)
    ipcRenderer.on(IPC.importProgress, handler)
    return () => ipcRenderer.removeListener(IPC.importProgress, handler)
  }
}

contextBridge.exposeInMainWorld('workbench', api)
