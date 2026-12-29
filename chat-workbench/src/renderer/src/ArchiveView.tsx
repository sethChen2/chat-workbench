import { useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react'
import type {
  BackupSummary,
  ConversationSummary,
  ExportChatsResult,
  ExportFormat,
  MessageRecord,
  SourceId
} from '../../shared/ipc'
import { Icon } from './icons'

type Range = 'all' | '7' | '30' | 'custom'
type Scope = 'current' | 'selected' | 'all'

/**
 * Long chats hold thousands of messages; rendering all of them at once froze the
 * window for about a second on every switch. Show a small window of the newest
 * messages and pull older ones in as the user scrolls toward the top.
 */
const MESSAGE_WINDOW = 120
const MESSAGE_WINDOW_STEP = 160
const RESULT_PREVIEW_CHARS = 180

interface Props {
  /** 微信与 QQ 是两个独立模块，阅读区只读本模块的数据。 */
  source: SourceId
  /** 阅读区只看当前登录账号的数据；换账号即换整个可读、可导出范围。 */
  accountId?: string
  refreshKey: number
  onArchiveChanged: () => void
  onStartBackup: () => void
}

const SOURCE_LABEL: Record<SourceId, string> = { wechat: '微信', qq: 'QQ' }

const KIND_LABEL: Record<string, string> = {
  text: '文字',
  image: '图片',
  voice: '语音',
  video: '视频',
  emoji: '表情',
  file: '文件',
  link: '链接',
  system: '系统消息',
  other: '消息'
}

const FORMATS: { id: ExportFormat; label: string; tag?: string; desc: string }[] = [
  { id: 'html', label: 'HTML 网页', tag: '推荐', desc: '生成一个网页文件，双击用浏览器打开就能读，排版和颜色最舒服。' },
  { id: 'csv', label: 'CSV 表格', desc: '可以用 Excel / WPS 打开，按行筛选和统计。' },
  { id: 'txt', label: 'TXT 文本', desc: '纯文本，任何设备都能打开。' },
  { id: 'markdown', label: 'Markdown', desc: '适合导入笔记软件，保留日期和发送者。' },
  { id: 'json', label: 'JSON', desc: '结构化数据，适合交给其他程序处理。' },
  { id: 'jsonl', label: 'JSON Lines', desc: '每行一条消息，适合批量分析。' }
]

/** Every kind the archive can hold; the export drawer lets you keep a subset. */
const EXPORT_KINDS = ['text', 'image', 'voice', 'video', 'emoji', 'file', 'link', 'system', 'other']

function hueOf(name: string): number {
  let hash = 0
  for (let index = 0; index < name.length; index += 1) {
    hash = (hash * 31 + name.charCodeAt(index)) % 360
  }
  return hash
}

function shortTime(timestamp: number): string {
  const date = new Date(timestamp)
  return `${String(date.getMonth() + 1).padStart(2, '0')}/${String(date.getDate()).padStart(2, '0')} ${String(
    date.getHours()
  ).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

function dayLabel(timestamp: number): string {
  const date = new Date(timestamp)
  const today = new Date()
  const startOf = (value: Date): number =>
    new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime()
  const delta = Math.round((startOf(today) - startOf(date)) / 86_400_000)
  const label = date.toLocaleDateString('zh-CN')
  if (delta === 0) return `今天 · ${label}`
  if (delta === 1) return `昨天 · ${label}`
  return label
}

function highlight(text: string, keyword: string): ReactNode {
  if (!keyword) return text
  const escaped = keyword.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const parts = text.split(new RegExp(`(${escaped})`, 'gi'))
  const lower = keyword.toLowerCase()
  return parts.map((part, index) =>
    part.toLowerCase() === lower ? <mark key={index}>{part}</mark> : part
  )
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`
}

interface DayBlock {
  kind: 'day'
  key: string
  label: string
}
interface GroupBlock {
  kind: 'group'
  key: string
  sender: string
  senderKey: string
  items: MessageRecord[]
}

function buildBlocks(messages: MessageRecord[]): (DayBlock | GroupBlock)[] {
  const blocks: (DayBlock | GroupBlock)[] = []
  let lastDay = ''
  let group: GroupBlock | null = null
  for (const message of messages) {
    const day = new Date(message.sentAt).toDateString()
    if (day !== lastDay) {
      blocks.push({ kind: 'day', key: `day-${day}-${message.id}`, label: dayLabel(message.sentAt) })
      lastDay = day
      group = null
    }
    if (group && group.sender === message.senderName) {
      group.items.push(message)
    } else {
      group = {
        kind: 'group',
        key: `group-${message.id}`,
        sender: message.senderName,
        senderKey: message.senderKey ?? '',
        items: [message]
      }
      blocks.push(group)
    }
  }
  return blocks
}

/** Real avatar when one was recovered; groups without an icon show a member collage. */
function Avatar({
  name,
  src,
  members,
  large
}: {
  name: string
  src?: string
  members?: string[]
  large?: boolean
}): React.JSX.Element {
  const className = large ? 'ax2-avatar large' : 'ax2-avatar'
  if (!src && members && members.length >= 1) {
    const pics = members.slice(0, 4)
    const cols = pics.length === 4 ? 2 : pics.length === 2 ? 2 : pics.length
    return (
      <span
        className={`${className} mosaic`}
        style={{
          ['--hue' as string]: hueOf(name),
          gridTemplateColumns: `repeat(${cols}, 1fr)`,
          gridTemplateRows: pics.length > cols ? 'repeat(2, 1fr)' : '1fr'
        }}
      >
        {pics.map((picture, index) => (
          <img key={index} src={picture} alt="" draggable={false} />
        ))}
      </span>
    )
  }
  return (
    <span className={className} style={{ ['--hue' as string]: hueOf(name) }}>
      {src ? <img src={src} alt="" draggable={false} /> : (name || '?').trim().slice(0, 1)}
    </span>
  )
}

function memberPictures(avatarMap: Record<string, string>, keys?: string[]): string[] {
  return (keys ?? []).map((key) => avatarMap[key]).filter((value): value is string => Boolean(value))
}

export function ArchiveView({
  source,
  accountId,
  refreshKey,
  onArchiveChanged,
  onStartBackup
}: Props): React.JSX.Element {
  const sourceName = SOURCE_LABEL[source]
  const [conversations, setConversations] = useState<ConversationSummary[]>([])
  const [loaded, setLoaded] = useState(false)
  const [activeId, setActiveId] = useState<string | null>(null)
  const [messages, setMessages] = useState<MessageRecord[]>([])
  const [listQuery, setListQuery] = useState('')
  const [searchResults, setSearchResults] = useState<MessageRecord[] | null>(null)
  const [searchedKeyword, setSearchedKeyword] = useState('')
  const [searching, setSearching] = useState(false)
  const [chatQuery, setChatQuery] = useState('')
  const [selecting, setSelecting] = useState(false)
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [summary, setSummary] = useState<BackupSummary | null>(null)
  const [exportOpen, setExportOpen] = useState(false)
  const [exportFormat, setExportFormat] = useState<ExportFormat>('html')
  const [exportKinds, setExportKinds] = useState<string[]>(EXPORT_KINDS)
  const [range, setRange] = useState<Range>('all')
  const [customFrom, setCustomFrom] = useState('')
  const [customTo, setCustomTo] = useState('')
  const [scope, setScope] = useState<Scope>('current')
  const [exporting, setExporting] = useState(false)
  const [lastExport, setLastExport] = useState<string | null>(null)
  const [exportError, setExportError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [windowSize, setWindowSize] = useState(MESSAGE_WINDOW)
  const [avatars, setAvatars] = useState<Record<string, string>>({})
  /** Keys already fetched (or in flight); avoids re-sending the same pictures. */
  const requestedAvatarsRef = useRef<Set<string>>(new Set())
  const threadRef = useRef<HTMLDivElement | null>(null)
  /** Scroll height captured before prepending older messages, so the reading position stays put. */
  const keepScrollRef = useRef<number | null>(null)

  const showingSearch = searchResults !== null
  const keyword = showingSearch ? searchedKeyword : ''

  const activeConversation = useMemo(
    () => conversations.find((item) => item.id === activeId) ?? null,
    [conversations, activeId]
  )
  const conversationMap = useMemo(() => {
    const map = new Map<string, ConversationSummary>()
    for (const item of conversations) map.set(item.id, item)
    return map
  }, [conversations])

  const visibleConversations = useMemo(() => {
    const query = listQuery.trim().toLowerCase()
    if (!query) return conversations
    return conversations.filter((item) => item.title.toLowerCase().includes(query))
  }, [conversations, listQuery])

  const markedMessages = useMemo(() => {
    const query = chatQuery.trim().toLowerCase()
    if (!query) return messages
    return messages.filter((message) => message.body.toLowerCase().includes(query))
  }, [messages, chatQuery])

  const visibleMessages = useMemo(
    () => (markedMessages.length > windowSize ? markedMessages.slice(-windowSize) : markedMessages),
    [markedMessages, windowSize]
  )
  const hiddenCount = markedMessages.length - visibleMessages.length
  const blocks = useMemo(() => buildBlocks(visibleMessages), [visibleMessages])

  const bucket = useMemo(() => {
    if (!summary) return undefined
    if (!accountId) return summary[source]
    const hit = summary.accounts.find(
      (item) => item.source === source && item.accountId === accountId
    )
    return hit ? { conversations: hit.conversations, messages: hit.messages } : { conversations: 0, messages: 0 }
  }, [summary, source, accountId])

  const totalConversations = bucket ? bucket.conversations : conversations.length
  const totalMessages = bucket
    ? bucket.messages
    : conversations.reduce((sum, item) => sum + item.messageCount, 0)

  useEffect(() => {
    let cancelled = false
    setError(null)
    window.workbench
      .listConversations(source, accountId)
      .then((list) => {
        if (cancelled) return
        setConversations(list)
        setLoaded(true)
        setActiveId((previous) =>
          list.some((item) => item.id === previous) ? previous : (list[0]?.id ?? null)
        )
      })
      .catch((cause) => {
        if (!cancelled) {
          setLoaded(true)
          setError(cause instanceof Error ? cause.message : String(cause))
        }
      })
    return () => {
      cancelled = true
    }
  }, [source, accountId, refreshKey])

  useEffect(() => {
    if (!activeId) {
      setMessages([])
      return
    }
    let cancelled = false
    window.workbench
      .listMessages(activeId)
      .then((list) => {
        if (!cancelled) setMessages(list)
      })
      .catch((cause) => {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause))
      })
    return () => {
      cancelled = true
    }
  }, [activeId, refreshKey])

  useEffect(() => {
    const keys = conversations
      .flatMap((item) => [item.avatarKey ?? '', ...(item.memberKeys ?? [])])
      .filter((key) => key && !requestedAvatarsRef.current.has(key))
    if (keys.length === 0) return
    keys.forEach((key) => requestedAvatarsRef.current.add(key))
    window.workbench
      .avatars(source, accountId, keys)
      .then((map) => {
        if (Object.keys(map).length > 0) {
          setAvatars((previous) => ({ ...previous, ...map }))
        }
      })
      .catch(() => undefined)
  }, [conversations, source, accountId])

  useEffect(() => {
    const keys = messages
      .map((item) => item.senderKey ?? '')
      .filter((key) => key && !requestedAvatarsRef.current.has(key))
    if (keys.length === 0) return
    keys.forEach((key) => requestedAvatarsRef.current.add(key))
    window.workbench
      .avatars(source, accountId, keys)
      .then((map) => {
        if (Object.keys(map).length > 0) {
          setAvatars((previous) => ({ ...previous, ...map }))
        }
      })
      .catch(() => undefined)
  }, [messages, source, accountId])

  useEffect(() => {
    let cancelled = false
    window.workbench
      .backupSummary()
      .then((value) => {
        if (!cancelled) setSummary(value)
      })
      .catch(() => {
        if (!cancelled) setSummary(null)
      })
    return () => {
      cancelled = true
    }
  }, [refreshKey])

  useEffect(() => {
    setChatQuery('')
    setWindowSize(MESSAGE_WINDOW)
    keepScrollRef.current = null
  }, [activeId])

  useEffect(() => {
    setWindowSize(MESSAGE_WINDOW)
    keepScrollRef.current = null
  }, [chatQuery])

  useEffect(() => {
    const node = threadRef.current
    if (!node) return
    // Reading a chat starts at the newest message; a search result list starts
    // at the best match, so scrolling it to the end would hide the top hits.
    node.scrollTop = showingSearch ? 0 : node.scrollHeight
  }, [activeId, messages, chatQuery, showingSearch, searchResults])

  // Prepending older messages moves everything down; compensate so the text the
  // reader was looking at does not jump.
  useLayoutEffect(() => {
    const node = threadRef.current
    const previous = keepScrollRef.current
    keepScrollRef.current = null
    if (!node || previous === null) return
    node.scrollTop += node.scrollHeight - previous
  }, [windowSize])

  const loadOlder = (): void => {
    if (hiddenCount <= 0 || keepScrollRef.current !== null) return
    const node = threadRef.current
    keepScrollRef.current = node ? node.scrollHeight : -1
    setWindowSize((value) => value + MESSAGE_WINDOW_STEP)
  }

  const handleThreadScroll = (): void => {
    if (showingSearch || hiddenCount <= 0) return
    const node = threadRef.current
    if (node && node.scrollTop < 120) loadOlder()
  }

  const runSearch = async (raw?: string): Promise<void> => {
    const trimmed = (raw ?? listQuery).trim()
    if (!trimmed) {
      setSearchResults(null)
      setSearchedKeyword('')
      return
    }
    setSearching(true)
    setError(null)
    setNotice(null)
    try {
      const result = await window.workbench.searchMessages(trimmed, source, accountId)
      setSearchResults(result)
      setSearchedKeyword(trimmed)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setSearching(false)
    }
  }

  const submitListSearch = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault()
    void runSearch()
  }

  const exitSearch = (): void => {
    setSearchResults(null)
    setSearchedKeyword('')
  }

  const openFromSearch = (message: MessageRecord): void => {
    setActiveId(message.conversationId)
    exitSearch()
  }

  const toggleSelect = (id: string): void => {
    setSelectedIds((previous) => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const openExport = (): void => {
    setExportError(null)
    setScope(selecting && selectedIds.size > 0 ? 'selected' : 'current')
    setExportOpen(true)
  }

  const rangeBounds = (): { since: number | null; until: number | null } => {
    if (range === '7' || range === '30') {
      const days = range === '7' ? 7 : 30
      return { since: Date.now() - days * 86_400_000, until: null }
    }
    if (range === 'custom') {
      const since = customFrom ? new Date(`${customFrom}T00:00:00`).getTime() : null
      const until = customTo ? new Date(`${customTo}T23:59:59.999`).getTime() : null
      return { since: Number.isFinite(since as number) ? since : null, until: Number.isFinite(until as number) ? until : null }
    }
    return { since: null, until: null }
  }

  /** Per-kind counts of the open chat, shown on the export chips. */
  const kindCounts = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const message of messages) counts[message.kind] = (counts[message.kind] ?? 0) + 1
    return counts
  }, [messages])

  const toggleExportKind = (kind: string): void => {
    setExportKinds((previous) =>
      previous.includes(kind) ? previous.filter((item) => item !== kind) : [...previous, kind]
    )
  }

  const estimate = useMemo(() => {
    if (scope === 'current') {
      const bounds = range === '7' || range === '30'
        ? Date.now() - (range === '7' ? 7 : 30) * 86_400_000
        : null
      const pool = (bounds ? messages.filter((message) => message.sentAt >= bounds) : messages).filter(
        (message) => exportKinds.includes(message.kind)
      )
      const bytes = new TextEncoder().encode(pool.map((message) => message.body).join('\n')).length
      return { count: pool.length, bytes }
    }
    if (scope === 'selected') {
      const count = conversations
        .filter((conversation) => selectedIds.has(conversation.id))
        .reduce((sum, conversation) => sum + conversation.messageCount, 0)
      return { count, bytes: null as number | null }
    }
    return { count: totalMessages, bytes: null as number | null }
  }, [scope, range, messages, conversations, selectedIds, totalMessages, exportKinds])

  const runExport = async (): Promise<void> => {
    setExportError(null)
    if (exportKinds.length === 0) {
      setExportError('至少要保留一种内容（文字、语音、表情等）才能导出。')
      return
    }
    if (scope === 'current' && !activeId) {
      setExportError('请先在左边选一个聊天。')
      return
    }
    if (scope === 'selected' && selectedIds.size === 0) {
      setExportError('还没有选中聊天，请先在左边勾选。')
      return
    }
    if (range === 'custom') {
      const { since, until } = rangeBounds()
      if (since && until && since > until) {
        setExportError('开始日期不能晚于结束日期。')
        return
      }
    }
    try {
      const outDir = await window.workbench.pickDirectory()
      if (!outDir) return
      setExporting(true)
      const { since, until } = rangeBounds()
      const conversationIds =
        scope === 'all'
          ? undefined
          : scope === 'current'
            ? activeId
              ? [activeId]
              : undefined
            : Array.from(selectedIds)
      const result: ExportChatsResult = await window.workbench.exportChats({
        outDir,
        format: exportFormat,
        source,
        accountId,
        conversationIds,
        since,
        until,
        kinds: exportKinds
      })
      setLastExport(outDir)
      setExportOpen(false)
      setNotice(
        `已导出 ${result.messages.toLocaleString()} 条消息（${result.conversations} 个聊天），共 ${
          result.files.length
        } 个文件到：${outDir}`
      )
    } catch (cause) {
      setExportError(cause instanceof Error ? cause.message.replace(/^Error invoking remote method '[^']+':\s*/i, '') : String(cause))
    } finally {
      setExporting(false)
    }
  }

  const clearAll = async (): Promise<void> => {
    setError(null)
    setExportError(null)
    try {
      const result = await window.workbench.clearArchive(source, accountId)
      if (!result.ok) return
      setConversations([])
      setActiveId(null)
      setMessages([])
      setSearchResults(null)
      setSelectedIds(new Set())
      setSelecting(false)
      setSummary(null)
      setExportOpen(false)
      setNotice(
        accountId
          ? `已清空软件里这个账号的${sourceName}备份。同一边的其他账号和原始聊天都不受影响。`
          : `已清空软件里的${sourceName}备份。${sourceName}的原始聊天不受影响，随时可以重新备份。`
      )
      onArchiveChanged()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    }
  }

  if (loaded && conversations.length === 0 && !error) {
    return (
      <div className="ax2-empty">
        <span className="ax2-empty-icon">
          <Icon name="chat" size={22} />
        </span>
        <strong>还没有可查看的{sourceName}聊天</strong>
        <p>在上方点一下“一键备份”，等软件整理好{sourceName}的聊天，就能在这里直接读、直接搜。</p>
        <button className="primary" onClick={onStartBackup}>
          去备份{sourceName}聊天
        </button>
      </div>
    )
  }

  const drawerScopeCount =
    scope === 'all'
      ? totalConversations
      : scope === 'selected'
        ? selectedIds.size
        : activeConversation
          ? 1
          : 0
  const activeFormat = FORMATS.find((item) => item.id === exportFormat) ?? FORMATS[0]

  return (
    <div className="ax2">
      {/* chat list */}
      <aside className="ax2-list">
        <div className="ax2-list-head">
          <h2>聊天</h2>
          <div className="ax2-list-head-actions">
            <span>{conversations.length} 个</span>
            <button
              className={selecting ? 'ax2-mini active' : 'ax2-mini'}
              onClick={() => {
                setSelecting((value) => !value)
                if (selecting) setSelectedIds(new Set())
              }}
            >
              {selecting ? `已选 ${selectedIds.size}` : '多选'}
            </button>
          </div>
        </div>
        <form className="ax2-search" onSubmit={submitListSearch}>
          <Icon name="search" size={14} className="ax2-search-icon" />
          <input
            aria-label="搜索聊天或消息"
            value={listQuery}
            onChange={(event) => setListQuery(event.target.value)}
            placeholder="搜索聊天或消息，回车搜全文"
          />
          {listQuery ? (
            <button
              type="button"
              className="ax2-search-clear"
              aria-label="清空"
              onClick={() => {
                setListQuery('')
                exitSearch()
              }}
            >
              <Icon name="close" size={12} />
            </button>
          ) : null}
        </form>
        {listQuery.trim() ? (
          <button
            type="button"
            className="ax2-search-all"
            onClick={() => void runSearch()}
            disabled={searching}
          >
            <Icon name="search" size={13} />
            {searching ? '正在搜索…' : `在本机${sourceName}聊天里搜索“${listQuery.trim()}”`}
          </button>
        ) : null}
        <div className="ax2-chats">
          {visibleConversations.length === 0 ? (
            <p className="ax2-list-note">
              {listQuery.trim() ? '没有名称匹配的聊天，可以试试上面的全文搜索。' : '这里还没有聊天。'}
            </p>
          ) : null}
          {visibleConversations.map((conversation) => {
            const marked = selectedIds.has(conversation.id)
            return (
              <button
                key={conversation.id}
                className={
                  (selecting ? marked : !showingSearch && conversation.id === activeId)
                    ? 'ax2-chat active'
                    : 'ax2-chat'
                }
                onClick={() => {
                  if (selecting) toggleSelect(conversation.id)
                  else {
                    setActiveId(conversation.id)
                    exitSearch()
                  }
                }}
              >
                {selecting ? (
                  <span className={marked ? 'ax2-check on' : 'ax2-check'}>
                    {marked ? <Icon name="check" size={10} /> : null}
                  </span>
                ) : (
                  <Avatar
                    name={conversation.title}
                    src={conversation.avatarKey ? avatars[conversation.avatarKey] : undefined}
                    members={memberPictures(avatars, conversation.memberKeys)}
                  />
                )}
                <span className="ax2-chat-body">
                  <span className="ax2-chat-title">{conversation.title}</span>
                  <span className="ax2-chat-meta">
                    {conversation.messageCount.toLocaleString()} 条消息
                  </span>
                </span>
              </button>
            )
          })}
        </div>
        <p className="ax2-list-hint">
          {selecting ? '点聊天勾选，勾好后点右上角“导出…”' : '左边选聊天，中间直接读；想保存时再点“导出…”'}
        </p>
      </aside>

      {/* reading pane */}
      <main className="ax2-main">
        <header className="ax2-head">
          {activeConversation ? (
            <Avatar
              name={activeConversation.title}
              src={
                activeConversation.avatarKey ? avatars[activeConversation.avatarKey] : undefined
              }
              members={memberPictures(avatars, activeConversation.memberKeys)}
              large
            />
          ) : (
            <Avatar name="" large />
          )}
          <div className="ax2-head-title">
            <h1>{showingSearch ? `搜索“${keyword}”` : activeConversation?.title ?? '选择一个聊天'}</h1>
            <p>
              {showingSearch
                ? `在全部备份中找到 ${searchResults?.length ?? 0} 条消息，点一条可打开原聊天`
                : activeConversation
                  ? `${activeConversation.messageCount.toLocaleString()} 条消息 · 显示最近 ${messages.length.toLocaleString()} 条`
                  : '从左边选一个聊天开始阅读'}
            </p>
          </div>
          <div className="ax2-head-actions">
            {showingSearch ? (
              <button className="ax2-ghost" onClick={exitSearch}>
                退出搜索
              </button>
            ) : null}
            <button className="primary ax2-export-open" onClick={openExport} disabled={!activeConversation && !selecting}>
              <Icon name="export" size={14} />
              导出…
            </button>
          </div>
        </header>

        {!showingSearch ? (
          <div className="ax2-toolbar">
            <span className="ax2-search-inline">
              <Icon name="search" size={13} />
              <input
                aria-label="在当前聊天中搜索"
                value={chatQuery}
                onChange={(event) => setChatQuery(event.target.value)}
                placeholder="在这个聊天里搜…"
              />
              {chatQuery ? (
                <button type="button" aria-label="清空" onClick={() => setChatQuery('')}>
                  <Icon name="close" size={11} />
                </button>
              ) : null}
            </span>
            {chatQuery ? (
              <span className="ax2-counter">找到 {markedMessages.length} 条</span>
            ) : (
              <span className="ax2-counter">共 {activeConversation?.messageCount ?? messages.length} 条消息</span>
            )}
          </div>
        ) : null}

        {error ? (
          <div className="error notice ax2-alert">
            <Icon name="alert" size={14} />
            <span>{error}</span>
          </div>
        ) : null}
        {notice ? (
          <div className="ax2-notice">
            <Icon name="check" size={13} />
            <span>{notice}</span>
            <button className="ax2-notice-close" onClick={() => setNotice(null)} aria-label="关闭提示">
              <Icon name="close" size={11} />
            </button>
          </div>
        ) : null}

        {showingSearch ? (
          <div className="ax2-results" ref={threadRef}>
            {(searchResults ?? []).length === 0 ? (
              <p className="ax2-thread-empty">没有匹配的消息，换个关键词试试。</p>
            ) : null}
            {(searchResults ?? []).map((message) => (
              <button
                key={message.id}
                className="ax2-result"
                onClick={() => openFromSearch(message)}
              >
                <span className="ax2-result-head">
                  <strong>{conversationMap.get(message.conversationId)?.title ?? '聊天'}</strong>
                  <span>{shortTime(message.sentAt)}</span>
                </span>
                <span className="ax2-result-meta">
                  {message.senderName || '未知'} · {KIND_LABEL[message.kind] ?? message.kind}
                </span>
                <p>
                  {highlight(
                    message.body.length > RESULT_PREVIEW_CHARS
                      ? `${message.body.slice(0, RESULT_PREVIEW_CHARS)}…`
                      : message.body,
                    keyword
                  )}
                </p>
              </button>
            ))}
          </div>
        ) : (
          <div className="ax2-thread" ref={threadRef} onScroll={handleThreadScroll}>
            {hiddenCount > 0 ? (
              <button type="button" className="ax2-load-older" onClick={loadOlder}>
                显示更早的消息（还有 {hiddenCount.toLocaleString()} 条）
              </button>
            ) : null}
            {blocks.map((block) =>
              block.kind === 'day' ? (
                <div className="ax2-day" key={block.key}>
                  <span>{block.label}</span>
                </div>
              ) : (
                <div className="ax2-group" key={block.key}>
                  <Avatar
                    name={block.sender}
                    src={block.senderKey ? avatars[block.senderKey] : undefined}
                  />
                  <div className="ax2-group-body">
                    <span className="ax2-sender">{block.sender || '未知'}</span>
                    {block.items.map((message) => (
                      <div className="ax2-bubble" key={message.id}>
                        {message.kind !== 'text' ? (
                          <span className="ax2-kind">{KIND_LABEL[message.kind] ?? message.kind}</span>
                        ) : null}
                        <p>{highlight(message.body, keyword)}</p>
                        <span className="ax2-time">{shortTime(message.sentAt)}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )
            )}
            {markedMessages.length === 0 ? (
              <p className="ax2-thread-empty">
                {chatQuery ? '这个聊天里没有匹配的消息。' : '这个聊天还没有消息。'}
              </p>
            ) : null}
          </div>
        )}
      </main>

      {/* export drawer */}
      {exportOpen ? (
        <>
          <div className="ax2-scrim" onClick={() => !exporting && setExportOpen(false)} />
          <aside className="ax2-drawer" role="dialog" aria-label="导出聊天记录">
            <header className="ax2-drawer-head">
              <div>
                <strong>导出聊天记录</strong>
                <span>看好了再导出，只导出你选的范围</span>
              </div>
              <button
                className="ax2-drawer-close"
                aria-label="关闭"
                onClick={() => !exporting && setExportOpen(false)}
              >
                <Icon name="close" size={14} />
              </button>
            </header>

            <div className="ax2-drawer-body">
              <section className="ax2-section">
                <h3>导出范围</h3>
                <div className="ax2-options">
                  <button
                    className={scope === 'current' ? 'ax2-option active' : 'ax2-option'}
                    onClick={() => setScope('current')}
                  >
                    <span className="ax2-option-dot" />
                    <span className="ax2-option-text">
                      <strong>当前聊天</strong>
                      <em>{activeConversation?.title ?? '还没有选聊天'}</em>
                    </span>
                  </button>
                  {selectedIds.size > 0 ? (
                    <button
                      className={scope === 'selected' ? 'ax2-option active' : 'ax2-option'}
                      onClick={() => setScope('selected')}
                    >
                      <span className="ax2-option-dot" />
                      <span className="ax2-option-text">
                        <strong>选中的聊天</strong>
                        <em>{selectedIds.size} 个聊天</em>
                      </span>
                    </button>
                  ) : null}
                  <button
                    className={scope === 'all' ? 'ax2-option active' : 'ax2-option'}
                    onClick={() => setScope('all')}
                  >
                    <span className="ax2-option-dot" />
                    <span className="ax2-option-text">
                      <strong>{accountId ? `这个账号的全部${sourceName}聊天` : `全部${sourceName}聊天`}</strong>
                      <em>{totalConversations} 个聊天 · {totalMessages.toLocaleString()} 条消息</em>
                    </span>
                  </button>
                </div>
                <p className="ax2-fine">
                  这次会导出 {drawerScopeCount} 个聊天。想只导出几个聊天，先关掉这里，在左边点“多选”勾选。
                </p>
              </section>

              <section className="ax2-section">
                <h3>时间范围</h3>
                <div className="ax2-segment">
                  {([
                    ['all', '全部时间'],
                    ['7', '最近 7 天'],
                    ['30', '最近 30 天'],
                    ['custom', '自定义']
                  ] as [Range, string][]).map(([value, label]) => (
                    <button
                      key={value}
                      className={range === value ? 'active' : ''}
                      onClick={() => setRange(value)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                {range === 'custom' ? (
                  <div className="ax2-dates">
                    <label>
                      从
                      <input
                        type="date"
                        value={customFrom}
                        onChange={(event) => setCustomFrom(event.target.value)}
                      />
                    </label>
                    <label>
                      到
                      <input
                        type="date"
                        value={customTo}
                        onChange={(event) => setCustomTo(event.target.value)}
                      />
                    </label>
                  </div>
                ) : null}
              </section>

              <section className="ax2-section">
                <h3>要包含的内容</h3>
                <div className="ax2-formats">
                  {EXPORT_KINDS.map((kind) => (
                    <button
                      key={kind}
                      className={exportKinds.includes(kind) ? 'ax2-format active' : 'ax2-format'}
                      onClick={() => toggleExportKind(kind)}
                    >
                      <strong>{KIND_LABEL[kind] ?? kind}</strong>
                      {scope === 'current' && activeId && kindCounts[kind] ? (
                        <span className="ax2-tag">{kindCounts[kind].toLocaleString()}</span>
                      ) : null}
                    </button>
                  ))}
                </div>
                <div className="ax2-segment">
                  <button
                    className={exportKinds.length === EXPORT_KINDS.length ? 'active' : ''}
                    onClick={() => setExportKinds(EXPORT_KINDS)}
                  >
                    全选
                  </button>
                  <button
                    className={exportKinds.length === 1 && exportKinds[0] === 'text' ? 'active' : ''}
                    onClick={() => setExportKinds(['text'])}
                  >
                    只看文字
                  </button>
                </div>
                <p className="ax2-fine">
                  语音会带上时长、位置会带上地点；图片、表情、文件的原始文件暂未导出，保留为文字标记。
                  {scope === 'current' && activeId ? ' 角标数字是当前聊天里这一类的条数。' : ''}
                </p>
              </section>

              <section className="ax2-section">
                <h3>文件格式</h3>
                <div className="ax2-formats">
                  {FORMATS.map((format) => (
                    <button
                      key={format.id}
                      className={exportFormat === format.id ? 'ax2-format active' : 'ax2-format'}
                      onClick={() => setExportFormat(format.id)}
                    >
                      <strong>{format.label}</strong>
                      {format.tag ? <span className="ax2-tag">{format.tag}</span> : null}
                    </button>
                  ))}
                </div>
                <p className="ax2-fine">{activeFormat.desc}</p>
              </section>

              <div className="ax2-estimate">
                <span className="ax2-ready-dot" />
                <span>
                  预计约 {estimate.count.toLocaleString()} 条消息
                  {estimate.bytes !== null ? ` · 文本约 ${formatBytes(estimate.bytes)}` : ''}
                </span>
              </div>
              <p className="ax2-fine">条数为估算，实际以导出结果为准。导出只会写入你勾选的这几类内容。</p>

              {exportError ? (
                <div className="error notice ax2-alert">
                  <Icon name="alert" size={14} />
                  <span>{exportError}</span>
                </div>
              ) : null}

              <details className="ax2-danger">
                <summary>清空{accountId ? '这个账号的' : ''}{sourceName}备份</summary>
                <p>
                  只删除软件里保存的{accountId ? '这个账号的' : ''}{sourceName}备份，不动{sourceName}
                  里的原始聊天{accountId ? '，也不影响同一个客户端的其他账号和另一边的备份' : '，也不影响另一边的备份'}。清空后随时可以重新备份。
                </p>
                <button className="ax2-link-danger" onClick={() => void clearAll()} disabled={exporting}>
                  清空{accountId ? '这个账号的' : ''}{sourceName}备份…
                </button>
              </details>
            </div>

            <footer className="ax2-drawer-foot">
              <span className="ax2-foot-note" title={lastExport ?? undefined}>
                {lastExport ? `上次导出：${lastExport}` : '接下来选择保存文件夹'}
              </span>
              <div>
                <button className="ax2-ghost" onClick={() => !exporting && setExportOpen(false)}>
                  取消
                </button>
                <button className="primary" onClick={() => void runExport()} disabled={exporting}>
                  {exporting ? '正在导出…' : '选择文件夹并导出'}
                </button>
              </div>
            </footer>
          </aside>
        </>
      ) : null}
    </div>
  )
}
