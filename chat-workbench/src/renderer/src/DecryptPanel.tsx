import { useEffect, useMemo, useRef, useState } from 'react'
import type {
  AccountDescriptor,
  ColumnMapping,
  ExportFormat,
  ImportProgressEvent,
  TableInfo
} from '../../shared/ipc'
import { Icon } from './icons'

interface Props {
  account: AccountDescriptor
  onImported: () => void
}

const EMPTY_MAPPING: ColumnMapping = {
  conversation: '',
  sender: '',
  timestamp: '',
  body: '',
  messageId: '',
  kind: ''
}

const MAPPING_FIELDS: { key: keyof ColumnMapping; label: string; required?: boolean }[] = [
  { key: 'conversation', label: '会话 ID / 名称', required: true },
  { key: 'sender', label: '发送者' },
  { key: 'timestamp', label: '时间戳（秒 / 毫秒 / 微秒）', required: true },
  { key: 'body', label: '消息正文', required: true },
  { key: 'messageId', label: '平台消息 ID（用于去重）' },
  { key: 'kind', label: '消息类型' }
]

const GUESSES: { key: keyof ColumnMapping; patterns: RegExp[] }[] = [
  { key: 'conversation', patterns: [/talker/i, /conversation/i, /session/i, /chatroom/i, /peer/i, /^chat$/i, /wxid/i] },
  { key: 'sender', patterns: [/sender/i, /^from/i, /nick/i, /display/i, /real_?name/i, /^author/i] },
  { key: 'timestamp', patterns: [/createtime/i, /create_?time/i, /^time$/i, /timestamp/i, /sent_?time/i, /^ts$/i, /sortseq/i, /^date$/i] },
  { key: 'body', patterns: [/content/i, /^msg$/i, /message/i, /^text$/i, /body/i, /^str/i] },
  { key: 'messageId', patterns: [/msg_?id/i, /msg_?svr_?id/i, /local_?id/i, /^id$/i, /seq/i, /uuid/i] },
  { key: 'kind', patterns: [/msg_?type/i, /^type$/i, /^kind$/i, /sub_?type/i] }
]

/** Guesses a column per field; only used to pre-fill, the user can always override. */
function guessMapping(table: TableInfo | undefined): ColumnMapping {
  if (!table) return EMPTY_MAPPING
  const used = new Set<string>()
  const next = { ...EMPTY_MAPPING }
  for (const field of GUESSES) {
    const hit = table.columns.find(
      (column) => !used.has(column) && field.patterns.some((pattern) => pattern.test(column))
    )
    if (hit) {
      next[field.key] = hit
      used.add(hit)
    }
  }
  return next
}

/** 32/48 = 16 字节密钥（QQ NT 形态）；64/96 = 32 字节密钥（微信 4.x 形态）。 */
function looksLikeRawKey(value: string): boolean {
  const clean = value.trim().replace(/^x'/i, '').replace(/'$/, '')
  return /^[0-9a-f]+$/i.test(clean) && [32, 48, 64, 96].includes(clean.length)
}

function lineTone(line: string): string {
  if (line.startsWith('失败') || line.includes('跳过原因')) return 'err'
  if (line.startsWith('导入完成') || line.startsWith('导出完成')) return 'ok'
  return 'info'
}

/** Manual-key decrypt path: works today, independently of automatic key extraction. */
export function DecryptPanel({ account, onImported }: Props): React.JSX.Element {
  const preferred =
    account.source === 'qq'
      ? (account.databaseFiles.find((file) => /nt_msg\.db$/i.test(file)) ??
        account.databaseFiles[0])
      : (account.databaseFiles.find((file) => /message_0\.db$/i.test(file)) ??
        account.databaseFiles[0])
  const [db, setDb] = useState(preferred)
  const [rawKey, setRawKey] = useState('')
  const [reveal, setReveal] = useState(false)
  const [out, setOut] = useState('')
  const [busy, setBusy] = useState(false)
  const [log, setLog] = useState<string[]>([])
  const [tables, setTables] = useState<TableInfo[]>([])
  const [plainDb, setPlainDb] = useState('')
  const [selectedTable, setSelectedTable] = useState('')
  const [mapping, setMapping] = useState<ColumnMapping>(EMPTY_MAPPING)
  const [exportFormat, setExportFormat] = useState<ExportFormat>('csv')
  const [progress, setProgress] = useState<ImportProgressEvent | null>(null)
  const [recovering, setRecovering] = useState(false)
  const [keyOrigin, setKeyOrigin] = useState<string | null>(null)
  const [importStat, setImportStat] = useState<string | null>(null)
  const activeTable = tables.find((table) => table.name === selectedTable)
  const consoleRef = useRef<HTMLPreElement | null>(null)
  const keyIsRaw = looksLikeRawKey(rawKey)
  // Splitting the panel into "operate / inspect" columns only pays off once there
  // is something to inspect; before that the form stays full width.
  const hasOutput = tables.length > 0 || log.length > 0

  const append = (line: string): void => setLog((previous) => [...previous, line])

  // Long imports report progress from the sidecar; without this the window just
  // sits on "处理中…" with no evidence that anything is happening.
  useEffect(
    () =>
      window.workbench.onImportProgress((event) => {
        setProgress(event)
        setLog((previous) => [...previous, `· ${event.message}`])
        if (event.stage === 'done' || event.stage === 'error') {
          window.setTimeout(() => setProgress(null), 900)
        }
      }),
    []
  )

  useEffect(() => {
    const node = consoleRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [log])

  const percent = useMemo(() => {
    if (!progress?.total || !progress.current) return null
    return Math.min(100, Math.round((progress.current / progress.total) * 100))
  }, [progress])

  const cancel = async (): Promise<void> => {
    append('正在取消…')
    await window.workbench.cancel()
  }

  // Ask the sidecar to read the key out of the running client. The returned key
  // has already been validated against this exact database, so a success here
  // means the next "验证并解密" will work.
  const recover = async (): Promise<void> => {
    setRecovering(true)
    setKeyOrigin(null)
    try {
      append('正在从运行中的客户端只读内存里查找密钥…')
      const result = await window.workbench.recoverKey({ db })
      if (!result.ok) {
        const detail = [
          result.reason,
          result.scannedMb ? `已扫描 ${result.scannedMb} MB` : null,
          result.targets?.length ? `候选进程 ${result.targets.map((item) => item.name).join(' / ')}` : null
        ]
          .filter(Boolean)
          .join('；')
        append(`失败：${detail}`)
        return
      }
      setRawKey(result.key ?? '')
      setKeyOrigin(
        `${result.process?.name ?? '客户端'} (PID ${result.process?.pid ?? '?'}) · ${result.strategy ?? '内存扫描'} · ${result.profile ?? '默认参数'}`
      )
      append(
        `已取得密钥：${result.strategy ?? '内存扫描'}，验证通过（${result.profile ?? '默认参数'}），` +
          `扫描 ${result.scannedMb ?? 0} MB / ${result.candidates ?? 0} 个候选。`
      )
    } catch (cause) {
      append(`失败：${cause instanceof Error ? cause.message : String(cause)}`)
    } finally {
      setRecovering(false)
    }
  }

  const chooseOutput = async (): Promise<void> => {
    const name = db.split(/[\\/]/).pop()?.replace(/\.db$/i, '') ?? 'export'
    const target = await window.workbench.pickSavePath(`${name}.plain.db`)
    if (target) setOut(target)
  }

  const selectTable = (name: string): void => {
    setSelectedTable(name)
    setMapping(guessMapping(tables.find((table) => table.name === name)))
    setImportStat(null)
  }

  const run = async (): Promise<void> => {
    setBusy(true)
    setTables([])
    setLog([])
    setImportStat(null)
    try {
      const secret = rawKey.trim()
      if (!secret) {
        throw new Error(
          account.source === 'qq'
            ? '请输入 nt_msg.db 口令（16 字节，或 32 位十六进制）。'
            : '请输入数据库密钥（32 / 64 / 96 位十六进制）。'
        )
      }
      if (!out) throw new Error('请选择明文库输出位置。')
      const asRawKey = looksLikeRawKey(secret)
      append(
        `正在用 SQLCipher 验证密钥并导出明文库…（按${asRawKey ? '原始密钥' : '口令'}处理）`
      )
      const result = await window.workbench.decrypt(
        asRawKey ? { db, out, rawKey: secret } : { db, out, passphrase: secret }
      )
      append(
        `导出完成：${result.output}（${result.size} 字节，参数组合 ${result.profile ?? '默认'}）`
      )
      const inspected = await window.workbench.tables(result.output)
      setTables(inspected.tables)
      setPlainDb(result.output)
      const firstTable = inspected.tables.find((table) => table.rows > 0)?.name ?? ''
      setSelectedTable(firstTable)
      setMapping(guessMapping(inspected.tables.find((table) => table.name === firstTable)))
      append(`读取到 ${inspected.tables.length} 张表。`)
      setRawKey('')
    } catch (cause) {
      append(`失败：${cause instanceof Error ? cause.message : String(cause)}`)
    } finally {
      setBusy(false)
    }
  }

  const runExport = async (): Promise<void> => {
    setBusy(true)
    try {
      if (!plainDb || !selectedTable) throw new Error('请先解密并选择要导出的表。')
      const outDir = await window.workbench.pickDirectory()
      if (!outDir) return
      const result = await window.workbench.exportTables({
        db: plainDb,
        outDir,
        tables: [selectedTable],
        format: exportFormat
      })
      append(
        `导出完成：${result.files
          .map((file) => `${file.path}（${file.rows} 行）`)
          .join('\n')}`
      )
    } catch (cause) {
      append(`失败：${cause instanceof Error ? cause.message : String(cause)}`)
    } finally {
      setBusy(false)
    }
  }

  const runImport = async (): Promise<void> => {
    setBusy(true)
    setImportStat(null)
    try {
      if (!plainDb || !selectedTable) throw new Error('请先解密并选择要导入的表。')
      const missing = MAPPING_FIELDS.filter((field) => field.required && !mapping[field.key])
      if (missing.length) {
        throw new Error(`请映射必填列：${missing.map((field) => field.label).join('、')}`)
      }
      append(`正在把 ${selectedTable} 导入统一归档…`)
      const result = await window.workbench.importTable({
        db: plainDb,
        table: selectedTable,
        source: account.source,
        accountId: account.accountId,
        mapping
      })
      append(
        `导入完成：读取 ${result.received} 行，新增 ${result.inserted} 条，` +
          `更新 ${result.updated ?? 0} 条，跳过 ${result.skipped ?? 0} 行。`
      )
      for (const reason of result.skippedReasons ?? []) append(`  跳过原因：${reason}`)
      setImportStat(
        `读取 ${result.received} · 新增 ${result.inserted} · 更新 ${result.updated ?? 0} · 跳过 ${result.skipped ?? 0}`
      )
      onImported()
    } catch (cause) {
      append(`失败：${cause instanceof Error ? cause.message : String(cause)}`)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="decrypt">
      <div className="decrypt-head">
        <h3>解密与导入</h3>
        <span className="hint-chip">
          <Icon name="shield" size={11} />
          密钥仅驻留内存
        </span>
      </div>

      <div className="decrypt-cols">
        <div className="decrypt-form">
          <div className="step">
            <span className="step-index">1</span>
            <div className="step-body">
              <label className="field">
                <span>数据库文件</span>
                <select value={db} onChange={(event) => setDb(event.target.value)}>
                  {account.databaseFiles.map((file) => (
                    <option key={file} value={file}>
                      {file.slice(account.databaseDir.length + 1)}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          </div>

          <div className="step">
            <span className="step-index">2</span>
            <div className="step-body">
              <div className="row key-row">
                <button disabled={busy || recovering} onClick={recover}>
                  <Icon name={recovering ? 'refresh' : 'key'} size={14} />
                  {recovering ? '正在读取密钥…' : '自动读取密钥'}
                </button>
                <span className="muted">客户端已登录并运行时可用；失败后再手动粘贴</span>
              </div>
              <label className="field">
                <span>
                  {account.source === 'qq'
                    ? '数据库密钥或口令（仅保存在内存中）'
                    : '数据库密钥（仅保存在内存中）'}
                </span>
                <span className="input-wrap">
                  <input
                    type={reveal ? 'text' : 'password'}
                    value={rawKey}
                    placeholder={
                      account.source === 'qq'
                        ? '32 位十六进制（16 字节密钥），或数据库口令'
                        : '64 位密钥，或 96 位密钥+salt'
                    }
                    onChange={(event) => setRawKey(event.target.value)}
                    autoComplete="off"
                    spellCheck={false}
                  />
                  <button
                    type="button"
                    className="icon-button"
                    aria-label={reveal ? '隐藏密钥' : '显示密钥'}
                    title={reveal ? '隐藏密钥' : '显示密钥'}
                    onClick={() => setReveal((value) => !value)}
                  >
                    <Icon name={reveal ? 'eyeOff' : 'eye'} size={15} />
                  </button>
                </span>
              </label>
              {keyOrigin ? (
                <p className="hint ok">
                  密钥来自 {keyOrigin}
                </p>
              ) : null}
              {rawKey ? (
                <p className={keyIsRaw ? 'hint ok' : 'hint'}>
                  {keyIsRaw ? '识别为原始密钥格式，将按 hex 直接解密' : '按口令（passphrase）处理'}
                </p>
              ) : null}
            </div>
          </div>

          <div className="step">
            <span className="step-index">3</span>
            <div className="step-body">
              <div className="row">
                <button onClick={chooseOutput}>
                  <Icon name="folder" size={14} />
                  选择输出位置
                </button>
                <span className={out ? 'path' : 'path muted'} title={out || undefined}>
                  {out || '尚未选择明文库输出位置'}
                </span>
              </div>
            </div>
          </div>

          <div className="row step-actions">
            <button className="primary" disabled={busy} onClick={run}>
              {busy ? '处理中…' : '验证并解密'}
            </button>
            {busy ? <button onClick={cancel}>取消</button> : null}
          </div>

          {progress ? (
            <div className={percent === null ? 'progress indeterminate' : 'progress'}>
              <div className="progress-bar" style={percent === null ? undefined : { width: `${percent}%` }} />
            </div>
          ) : null}

          <div className="tips">
            <p>
              <span>密钥</span>
              只在本进程内存中使用，解密成功后输入框会被清空。
            </p>
            <p>
              <span>明文库</span>
              会写在第 3 步选择的路径，属于未加密文件，用完请自行删除。
            </p>
            <p>
              <span>归档</span>
              可在“统一归档”页查看，并用“清空归档”一次性删除。
            </p>
          </div>
        </div>

        {hasOutput ? (
          <div className="decrypt-output">
            {log.length ? (
              <div className="console">
                <div className="console-head">
                  <span>运行日志</span>
                  <button className="link-button" onClick={() => setLog([])}>清空</button>
                </div>
                <pre className="console-body" ref={consoleRef}>
                  {log.map((line, index) => (
                    <span className={`line ${lineTone(line)}`} key={`${index}-${line.slice(0, 12)}`}>{line}</span>
                  ))}
                </pre>
              </div>
            ) : null}

            {importStat ? (
              <p className="stat-line">
                <Icon name="check" size={13} />
                {importStat}
              </p>
            ) : null}

            {tables.length ? (
              <div className="table-scroll">
                <table className="tables">
                  <thead>
                    <tr>
                      <th>表名</th>
                      <th className="num">行数</th>
                      <th className="num">列</th>
                    </tr>
                  </thead>
                  <tbody>
                    {tables.map((table) => (
                      <tr
                        key={table.name}
                        className={table.name === selectedTable ? 'selected' : undefined}
                        onClick={() => selectTable(table.name)}
                        title="点击选择该表"
                      >
                        <td>{table.name}</td>
                        <td className="num">{table.rows.toLocaleString()}</td>
                        <td className="num">{table.columns.length}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}

            {tables.length ? (
              <div className="import-panel">
                <div className="import-head">
                  <h4>导入统一归档</h4>
                  <button className="link-button" onClick={() => setMapping(guessMapping(activeTable))}>
                    重新自动匹配列
                  </button>
                </div>
                <p className="muted">已按列名自动预填映射，请核对必填项后再导入。</p>
                <label className="field">
                  <span>要导入的表</span>
                  <select value={selectedTable} onChange={(event) => selectTable(event.target.value)}>
                    <option value="">请选择表（也可直接点击上方表格行）</option>
                    {tables.map((table) => (
                      <option key={table.name} value={table.name}>
                        {table.name}（{table.rows} 行）
                      </option>
                    ))}
                  </select>
                </label>
                <div className="mapping-grid">
                  {MAPPING_FIELDS.map((field) => (
                    <label className="field" key={field.key}>
                      <span>
                        {field.label}
                        {field.required ? <em className="required">*</em> : null}
                      </span>
                      <select
                        value={mapping[field.key] ?? ''}
                        onChange={(event) =>
                          setMapping((previous) => ({
                            ...previous,
                            [field.key]: event.target.value
                          }))
                        }
                      >
                        <option value="">{field.required ? '请选择列' : '不映射'}</option>
                        {(activeTable?.columns ?? []).map((column) => (
                          <option key={column} value={column}>
                            {column}
                          </option>
                        ))}
                      </select>
                    </label>
                  ))}
                </div>
                <div className="row">
                  <select
                    className="format-select"
                    aria-label="明文表导出格式"
                    value={exportFormat}
                    onChange={(event) => setExportFormat(event.target.value as ExportFormat)}
                  >
                    <option value="csv">CSV</option>
                    <option value="jsonl">JSON Lines</option>
                    <option value="html">HTML</option>
                    <option value="json">JSON</option>
                    <option value="txt">TXT（制表符分隔）</option>
                    <option value="markdown">Markdown</option>
                  </select>
                  <button disabled={busy} onClick={runExport}>
                    导出所选表
                  </button>
                  <span className="toolbar-spacer" />
                  <button className="primary" disabled={busy} onClick={runImport}>
                    {busy ? '处理中…' : '导入并查看归档'}
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        ) : (
          <div className="decrypt-placeholder">
            <Icon name="database" size={18} />
            <strong>解密后在这里继续</strong>
            <p>表清单、列映射与导入进度会出现在这一侧，方便和左边的输入对照填写。</p>
          </div>
        )}
      </div>
    </div>
  )
}
