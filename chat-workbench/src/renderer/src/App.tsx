import { useCallback, useEffect, useRef, useState } from 'react'
import type {
  AccountDescriptor,
  AutoBackupResult,
  BackupSummary,
  DetectResult,
  ImportProgressEvent,
  SourceId
} from '../../shared/ipc'
import { DecryptPanel } from './DecryptPanel'
import { ArchiveView } from './ArchiveView'
import { Icon } from './icons'

interface SourceMeta {
  name: string
  symbol: string
  summary: string
  runningHint: string
  steps: string[]
}

const SOURCE_META: Record<SourceId, SourceMeta> = {
  wechat: {
    name: '微信',
    symbol: '微',
    summary: '只整理微信里的文字聊天：自动认账号、自动取钥匙，不用选文件、不用填密码。',
    runningHint: '备份期间微信可以继续用，不用关掉。',
    steps: ['找到微信账号和聊天记录', '自动读取微信自己保存的钥匙', '把文字聊天整理进软件']
  },
  qq: {
    name: 'QQ',
    symbol: 'Q',
    summary: '只整理 QQ 里的文字聊天：自动认账号、自动取钥匙，不用选文件、不用填密码。',
    runningHint: '备份期间 QQ 可以继续用，不用关掉。',
    steps: ['找到 QQ 账号和聊天记录', '自动读取 QQ 自己保存的钥匙', '把文字聊天整理进软件']
  }
}

const SOURCES: SourceId[] = ['wechat', 'qq']

type BackupPhase = 'idle' | 'running' | 'done' | 'error'

interface BackupState {
  phase: BackupPhase
  stage: ImportProgressEvent['stage'] | null
  message: string
  percent: number | null
  log: string[]
  summary?: AutoBackupResult
  error?: string
}

const IDLE: BackupState = { phase: 'idle', stage: null, message: '', percent: null, log: [] }

/** Electron wraps IPC errors; show only the part written for humans. */
function cleanError(raw: unknown): string {
  const text = raw instanceof Error ? raw.message : String(raw)
  return text.replace(/^Error invoking remote method '[^']+':\s*(Error:\s*)?/i, '').trim()
}

function accountLabel(source: SourceId, account: AccountDescriptor, index: number): string {
  if (source === 'qq' && /^\d{5,}$/.test(account.accountId)) return `QQ ${account.accountId}`
  if (source === 'wechat') return `微信账号 ${index + 1}`
  return account.accountId
}

function pickAccount(result: DetectResult | undefined, preferred?: string): AccountDescriptor | undefined {
  if (!result?.accounts.length) return undefined
  return result.accounts.find((item) => item.accountId === preferred) ?? result.accounts[0]
}

/**
 * Backup totals for one client *and* one login. Switching account must change
 * the numbers, the chat list and the export scope, so never fall back to the
 * whole-client total when a specific account is selected.
 */
function summaryFor(
  summaries: BackupSummary | null,
  source: SourceId,
  accountId?: string
): { conversations: number; messages: number } | undefined {
  if (!summaries) return undefined
  if (!accountId) return summaries[source]
  const hit = summaries.accounts.find(
    (item) => item.source === source && item.accountId === accountId
  )
  return hit ? { conversations: hit.conversations, messages: hit.messages } : { conversations: 0, messages: 0 }
}

interface ModuleProps {
  source: SourceId
  accountId?: string
  result: DetectResult | undefined
  pending: boolean
  backup: BackupState
  summary: { conversations: number; messages: number } | undefined
  archiveRevision: number
  notice: string | null
  onDismissNotice: () => void
  onDetect: () => void
  onPickFolder: () => void
  onSelectAccount: (accountId: string) => void
  onStart: () => void
  onCancel: () => void
  onArchiveChanged: () => void
}

function SourceModule({
  source,
  accountId,
  result,
  pending,
  backup,
  summary,
  archiveRevision,
  notice,
  onDismissNotice,
  onDetect,
  onPickFolder,
  onSelectAccount,
  onStart,
  onCancel,
  onArchiveChanged
}: ModuleProps): React.JSX.Element {
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const meta = SOURCE_META[source]
  const accounts = result?.accounts ?? []
  const account = pickAccount(result, accountId)
  const accountIndex = account ? Math.max(0, accounts.findIndex((item) => item.accountId === account.accountId)) : 0
  const running = backup.phase === 'running'
  const failed = backup.phase === 'error'
  const clientReady = Boolean(result?.clientRunning)
  const hasBackup = Boolean(summary && summary.messages > 0)

  const statusText = pending
    ? `正在查找${meta.name}…`
    : !result
      ? '还没有检查'
      : !account
        ? `没有找到${meta.name}的聊天记录`
        : clientReady
          ? '可以开始'
          : `请先打开${meta.name}并登录`

  return (
    <section className={`wb-module ${source}`}>
      <header className="mod-head">
        <span className={`source-logo ${source}`}>{meta.symbol}</span>

        <div className="mod-title">
          <div className="mod-title-line">
            <h1>{meta.name}聊天记录</h1>
            <span
              className={
                pending ? 'status-pill live' : !account || !clientReady ? 'status-pill warn' : 'status-pill ok'
              }
            >
              {pending ? <span className="spinner" /> : null}
              {statusText}
            </span>
          </div>
          <p>
            {account ? (
              <>
                已找到 <strong>{accountLabel(source, account, accountIndex)}</strong>
                {hasBackup && summary ? (
                  <>
                    {' · '}已备份 {summary.conversations} 个聊天 · {summary.messages.toLocaleString()} 条消息
                  </>
                ) : (
                  ' · 还没有备份过'
                )}
              </>
            ) : (
              meta.summary
            )}
          </p>
        </div>

        <div className="mod-actions">
          {accounts.length > 1 ? (
            <div className="account-picker inline">
              {accounts.map((item, index) => (
                <button
                  key={item.accountId}
                  className={account?.accountId === item.accountId ? 'chip active' : 'chip'}
                  onClick={() => onSelectAccount(item.accountId)}
                  disabled={running}
                >
                  {accountLabel(source, item, index)}
                </button>
              ))}
            </div>
          ) : null}
          <button
            className={advancedOpen ? 'ax2-ghost mod-advanced-toggle active' : 'ax2-ghost mod-advanced-toggle'}
            onClick={() => setAdvancedOpen((value) => !value)}
          >
            高级选项
          </button>
          <button className="primary big-button compact" onClick={onStart} disabled={running || pending}>
            {running ? '正在备份…' : hasBackup ? '更新备份' : '一键备份'}
          </button>
          {running ? (
            <button className="ghost-button" onClick={onCancel}>
              取消
            </button>
          ) : null}
        </div>
      </header>

      {running ? (
        <div className="mod-progress">
          <div className={backup.percent === null ? 'progress indeterminate' : 'progress'}>
            <div
              className="progress-bar"
              style={backup.percent === null ? undefined : { width: `${backup.percent}%` }}
            />
          </div>
          <p>{backup.message || `正在准备${meta.name}的信息…`}</p>
        </div>
      ) : null}

      {notice ? (
        <div className="error notice mod-note">
          <Icon name="alert" size={15} />
          <span>{notice}</span>
          <button className="ax2-notice-close" onClick={onDismissNotice} aria-label="关闭提示">
            <Icon name="close" size={11} />
          </button>
        </div>
      ) : null}

      {failed ? (
        <div className="error notice mod-note">
          <Icon name="alert" size={15} />
          <span>
            <strong>这次没有备份成功：</strong>
            {backup.error}
          </span>
        </div>
      ) : null}

      {!running && backup.phase === 'done' && backup.summary ? (
        <div className="mod-done">
          <span className="result-check">
            <Icon name="check" size={13} />
          </span>
          <span>
            备份完成：{backup.summary.conversations} 个聊天，{backup.summary.messages.toLocaleString()} 条消息 · 用时{' '}
            {Math.max(1, Math.round(backup.summary.durationMs / 1000))} 秒
            {backup.summary.warnings.length ? ` · ${backup.summary.warnings[0]}` : ''}
          </span>
        </div>
      ) : null}

      {advancedOpen ? (
        <>
          <div className="mod-scrim" onClick={() => setAdvancedOpen(false)} />
          <div className="mod-advanced-pop" role="dialog" aria-label={`${meta.name}高级选项`}>
            <header>
              <div>
                <strong>高级选项 · {meta.name}</strong>
                <span>懂电脑的用户再用：手动选文件、手动填钥匙、导出表格</span>
              </div>
              <button className="ax2-drawer-close" aria-label="关闭" onClick={() => setAdvancedOpen(false)}>
                <Icon name="close" size={14} />
              </button>
            </header>
            <div className="mod-advanced-body">
              {account ? (
                <DecryptPanel account={account} onImported={onArchiveChanged} />
              ) : (
                <p className="muted">先让软件找到一个{meta.name}账号，这里才有可选的文件。</p>
              )}
            </div>
          </div>
        </>
      ) : null}

      <div className="mod-body">
        {hasBackup ? (
          <ArchiveView
            key={`${source}:${accountId ?? 'all'}`}
            source={source}
            accountId={accountId}
            refreshKey={archiveRevision}
            onArchiveChanged={onArchiveChanged}
            onStartBackup={onStart}
          />
        ) : (
          <div className="mod-guide">
            <span className={`source-logo large ${source}`}>{meta.symbol}</span>
            <h2>
              {account
                ? `还没有整理${accountLabel(source, account, accountIndex)}的聊天`
                : `没有找到${meta.name}的聊天记录`}
            </h2>
            <p className="muted">
              {account
                ? `点右上角“一键备份”，软件会自己完成下面三步。${meta.runningHint}`
                : `请先打开${meta.name}并登录，保持它开着，然后点“重新检查”。如果聊天记录放在别的盘或文件夹，可以手动选择。`}
            </p>
            <ol className="backup-steps mod-steps">
              {meta.steps.map((step, index) => (
                <li key={step} className={index === 0 && account ? 'done' : ''}>
                  <span className="step-dot">
                    {index === 0 && account ? <Icon name="check" size={11} /> : index + 1}
                  </span>
                  <span>{step}</span>
                </li>
              ))}
            </ol>
            <div className="mod-guide-actions">
              <button onClick={onDetect} disabled={pending}>
                <Icon name="refresh" size={14} />
                重新检查
              </button>
              <button onClick={onPickFolder} disabled={pending}>
                <Icon name="folder" size={14} />
                手动选择聊天记录文件夹
              </button>
            </div>
            <p className="mod-fine">
              软件离线运行，不联网、不上传，只读{meta.name}自己的本地数据；也不会修改或删除原始聊天记录。
            </p>
          </div>
        )}
      </div>
    </section>
  )
}

function App(): React.JSX.Element {
  const [active, setActive] = useState<SourceId>('wechat')
  const [results, setResults] = useState<Partial<Record<SourceId, DetectResult>>>({})
  const [pending, setPending] = useState<Partial<Record<SourceId, boolean>>>({})
  const [summaries, setSummaries] = useState<BackupSummary | null>(null)
  const [backups, setBackups] = useState<Partial<Record<SourceId, BackupState>>>({})
  const [selectedAccount, setSelectedAccount] = useState<Partial<Record<SourceId, string>>>({})
  const [notice, setNotice] = useState<Partial<Record<SourceId, string>>>({})
  const [archiveRevision, setArchiveRevision] = useState(0)
  const activeRef = useRef<SourceId | null>(null)
  /** 已经自动整理过的账号，避免失败后反复重试。 */
  const autoTriedRef = useRef<Set<string>>(new Set())

  const refreshSummary = useCallback(async () => {
    try {
      setSummaries(await window.workbench.backupSummary())
    } catch {
      // First run: no archive yet.
    }
  }, [])

  const runDetect = useCallback(async (source: SourceId, rootPath?: string): Promise<DetectResult | null> => {
    setPending((previous) => ({ ...previous, [source]: true }))
    try {
      const result = await window.workbench.detect(source, rootPath)
      setResults((previous) => ({ ...previous, [source]: result }))
      setSelectedAccount((previous) => {
        const keep = result.accounts.some((item) => item.accountId === previous[source])
        return keep ? previous : { ...previous, [source]: result.accounts[0]?.accountId }
      })
      return result
    } catch (cause) {
      setNotice((previous) => ({ ...previous, [source]: cleanError(cause) }))
      return null
    } finally {
      setPending((previous) => ({ ...previous, [source]: false }))
    }
  }, [])

  useEffect(() => {
    void runDetect('wechat')
    void runDetect('qq')
    void refreshSummary()
  }, [runDetect, refreshSummary])

  useEffect(
    () =>
      window.workbench.onImportProgress((event) => {
        const source = activeRef.current
        if (!source) return
        setBackups((previous) => {
          const state = previous[source]
          if (!state || state.phase !== 'running') return previous
          const percent =
            event.total && event.current
              ? Math.min(100, Math.round((event.current / event.total) * 100))
              : state.percent
          const log = [...state.log, event.message].slice(-40)
          return {
            ...previous,
            [source]: { ...state, stage: event.stage, message: event.message, percent, log }
          }
        })
      }),
    []
  )

  const pickFolder = async (source: SourceId): Promise<void> => {
    setNotice((previous) => ({ ...previous, [source]: '' }))
    try {
      const dir = await window.workbench.pickDirectory()
      if (!dir) return
      const result = await runDetect(source, dir)
      if (result && result.accounts.length === 0) {
        setNotice((previous) => ({
          ...previous,
          [source]: `这个文件夹里没有找到${SOURCE_META[source].name}的聊天记录。请选择包含聊天记录的那个文件夹，或直接把${SOURCE_META[source].name}的聊天记录位置告诉我们。`
        }))
      }
    } catch (cause) {
      setNotice((previous) => ({ ...previous, [source]: cleanError(cause) }))
    }
  }

  const startBackup = async (source: SourceId): Promise<void> => {
    if (activeRef.current) return
    const meta = SOURCE_META[source]
    setNotice((previous) => ({ ...previous, [source]: '' }))
    let result = results[source]
    let account = pickAccount(result, selectedAccount[source])
    if (!result || !account) {
      setNotice((previous) => ({ ...previous, [source]: `没有找到${meta.name}的聊天记录，请先打开${meta.name}并登录。` }))
      return
    }
    if (!result.clientRunning) {
      const again = await runDetect(source)
      if (again) {
        result = again
        account = pickAccount(again, selectedAccount[source])
      }
      if (!result?.clientRunning || !account) {
        setNotice((previous) => ({
          ...previous,
          [source]: `没有检测到正在运行的${meta.name}。请先打开${meta.name}并登录，保持它开着，然后再点一次“一键备份”。`
        }))
        return
      }
    }
    activeRef.current = source
    setBackups((previous) => ({
      ...previous,
      [source]: { phase: 'running', stage: 'locate', message: '正在准备…', percent: null, log: ['正在准备…'] }
    }))
    try {
      const summary = await window.workbench.autoBackup({
        source,
        accountId: account.accountId,
        databaseDir: account.databaseDir
      })
      setBackups((previous) => ({
        ...previous,
        [source]: {
          phase: 'done',
          stage: 'done',
          message: `备份完成：${summary.conversations} 个聊天，${summary.messages} 条消息`,
          percent: 100,
          log: previous[source]?.log ?? [],
          summary
        }
      }))
      setArchiveRevision((value) => value + 1)
      void refreshSummary()
    } catch (cause) {
      const message = cleanError(cause)
      if (message.includes('已取消')) {
        setBackups((previous) => ({ ...previous, [source]: { ...IDLE, message: '已取消' } }))
      } else {
        setBackups((previous) => ({
          ...previous,
          [source]: {
            phase: 'error',
            stage: 'error',
            message,
            percent: null,
            log: previous[source]?.log ?? [],
            error: message
          }
        }))
      }
    } finally {
      activeRef.current = null
    }
  }

  const cancelBackup = async (): Promise<void> => {
    await window.workbench.cancel()
  }

  // 和别的聊天工具一样，一打开就直接看到列表：如果当前账号还没有整理过，
  // 软件自动开始第一次整理，不需要用户先手动点一下“一键备份”。
  useEffect(() => {
    if (!summaries || activeRef.current) return
    const source = active
    const result = results[source]
    const account = pickAccount(result, selectedAccount[source])
    if (!result || !account || !result.clientRunning || pending[source]) return
    // 只在这个客户端一份备份都没有时自动整理；已有备份时直接显示列表，
    // 不让切换账号去猜哪个号登录过。
    if (summaries[source].messages > 0) return
    if (notice[source]) return
    const key = `${source}:${account.accountId}`
    if (autoTriedRef.current.has(key)) return
    autoTriedRef.current.add(key)
    void startBackup(source)
    // startBackup reads the latest render's state through closure; dependencies
    // below cover every input that decides whether auto-import should start.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, results, selectedAccount, summaries, backups, pending, notice])

  const handleArchiveChanged = (): void => {
    void refreshSummary()
    setArchiveRevision((value) => value + 1)
  }

  return (
    <div className="wb-shell">
      <aside className="wb-rail">
        <div className="wb-rail-logo" title="聊天记录备份">
          记
        </div>
        <nav className="wb-rail-nav">
          {SOURCES.map((source) => {
            const meta = SOURCE_META[source]
            const count = summaries ? summaries[source].messages : 0
            return (
              <button
                key={source}
                className={active === source ? `wb-rail-item active ${source}` : `wb-rail-item ${source}`}
                onClick={() => setActive(source)}
                title={`${meta.name}聊天记录`}
              >
                <span className={`wb-rail-src ${source}`}>{meta.symbol}</span>
                {count ? <em className="wb-rail-count">{count > 999 ? '999+' : count}</em> : null}
                <span className="wb-rail-label">{meta.name}</span>
              </button>
            )
          })}
        </nav>
        <div className="wb-rail-foot">
          <span className="wb-rail-dot" />
          <span>本地</span>
        </div>
      </aside>

      <div className="wb-main flush">
        <SourceModule
          key={active}
          source={active}
          accountId={selectedAccount[active]}
          result={results[active]}
          pending={Boolean(pending[active])}
          backup={backups[active] ?? IDLE}
          summary={summaryFor(summaries, active, selectedAccount[active])}
          archiveRevision={archiveRevision}
          notice={notice[active] || null}
          onDismissNotice={() => setNotice((previous) => ({ ...previous, [active]: '' }))}
          onDetect={() => void runDetect(active)}
          onPickFolder={() => void pickFolder(active)}
          onSelectAccount={(accountId) =>
            setSelectedAccount((previous) => ({ ...previous, [active]: accountId }))
          }
          onStart={() => void startBackup(active)}
          onCancel={() => void cancelBackup()}
          onArchiveChanged={handleArchiveChanged}
        />
      </div>
    </div>
  )
}

export default App
