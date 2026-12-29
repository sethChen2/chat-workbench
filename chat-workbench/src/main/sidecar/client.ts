import { spawn, ChildProcessWithoutNullStreams } from 'node:child_process'
import { createInterface, Interface } from 'node:readline'
import { join } from 'node:path'
import { app } from 'electron'
import type { ImportProgressEvent } from '../../shared/ipc'

interface PendingRequest {
  resolve: (value: unknown) => void
  reject: (reason: Error) => void
  timer: NodeJS.Timeout
}

/** Queries should answer immediately; anything slower is a wedged sidecar. */
export const QUERY_TIMEOUT_MS = 30_000
/** Decrypting or importing a multi-gigabyte database legitimately takes minutes. */
export const LONG_TIMEOUT_MS = 30 * 60_000

type ProgressListener = (event: ImportProgressEvent) => void

interface SidecarPayload {
  id?: number
  ok?: boolean
  result?: unknown
  error?: string
  event?: string
  message?: string
  stage?: string
  current?: number
  total?: number
}

/**
 * Single long-lived sidecar process; requests are correlated by id.
 *
 * The child can fail to start at all (no Python in a dev checkout, executable
 * quarantined by antivirus) and it can hang. Both cases used to crash or freeze
 * the host, so spawn errors, stdin errors, timeouts and cancellation all surface
 * as rejected requests with a readable message.
 */
export class SidecarClient {
  private child: ChildProcessWithoutNullStreams | null = null
  private reader: Interface | null = null
  private sequence = 0
  private pending = new Map<number, PendingRequest>()
  private listeners = new Set<ProgressListener>()

  private command(): { file: string; args: string[] } {
    if (app.getAppPath().toLowerCase().endsWith('.asar')) {
      return { file: join(process.resourcesPath, 'sidecar', 'cw-sidecar.exe'), args: [] }
    }
    return {
      file: 'python',
      args: [join(app.getAppPath(), 'sidecar', 'main.py')]
    }
  }

  onProgress(listener: ProgressListener): () => void {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  private failAll(error: Error): void {
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer)
      entry.reject(error)
    }
    this.pending.clear()
  }

  private shutdown(): void {
    this.reader?.close()
    this.reader = null
    const child = this.child
    this.child = null
    if (child && !child.killed) {
      try {
        child.kill()
      } catch {
        // The process is already gone; nothing else to release.
      }
    }
  }

  private handleLine(line: string): void {
    if (!line.trim()) return
    let payload: SidecarPayload
    try {
      payload = JSON.parse(line)
    } catch {
      return
    }
    if (payload.event === 'progress') {
      const event: ImportProgressEvent = {
        stage: (payload.stage as ImportProgressEvent['stage']) ?? 'project',
        message: payload.message ?? '',
        current: payload.current,
        total: payload.total
      }
      for (const listener of this.listeners) listener(event)
      return
    }
    const id = Number(payload.id)
    const entry = this.pending.get(id)
    if (!entry) return
    this.pending.delete(id)
    clearTimeout(entry.timer)
    if (payload.ok) entry.resolve(payload.result)
    else entry.reject(new Error(payload.error ?? '侧车返回未知错误'))
  }

  private ensureStarted(): ChildProcessWithoutNullStreams {
    if (this.child && !this.child.killed) return this.child
    const { file, args } = this.command()
    const child = spawn(file, args, {
      stdio: ['pipe', 'pipe', 'pipe'],
      // cw-sidecar.exe is a console program and this host has no console: without
      // this flag Windows gives the child its own console window, which stays on
      // screen for as long as the app runs.
      windowsHide: true,
      env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' }
    })
    this.child = child

    child.on('error', (error) => {
      // Without this listener an ENOENT from spawn is an uncaught exception and
      // takes the whole main process down.
      this.failAll(
        new Error(
          `无法启动解密侧车（${file}）：${error.message}。` +
            '开发环境请确认已安装 Python，安装版请确认 sidecar 目录未被安全软件隔离。'
        )
      )
      this.shutdown()
    })
    child.stdin.on('error', () => {
      this.failAll(new Error('解密侧车已关闭输入通道。'))
      this.shutdown()
    })

    this.reader = createInterface({ input: child.stdout })
    this.reader.on('line', (line) => this.handleLine(line))
    child.stderr.on('data', () => {
      // SQLCipher writes native diagnostics to stderr; never parse it.
    })
    child.on('exit', () => {
      this.failAll(new Error('解密侧车已退出'))
      this.child = null
    })
    return child
  }

  request<T>(op: string, args: object, timeoutMs = QUERY_TIMEOUT_MS): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      let child: ChildProcessWithoutNullStreams
      try {
        child = this.ensureStarted()
      } catch (error) {
        reject(error instanceof Error ? error : new Error(String(error)))
        return
      }
      const id = ++this.sequence
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`侧车在 ${Math.round(timeoutMs / 1000)} 秒内没有响应：${op}`))
        // A sidecar that cannot answer is unusable; drop it so the next request
        // starts a clean process instead of queueing behind a stuck command.
        this.shutdown()
      }, timeoutMs)
      this.pending.set(id, { resolve: resolve as (value: unknown) => void, reject, timer })
      try {
        child.stdin.write(JSON.stringify({ id, op, args }) + '\n')
      } catch (error) {
        clearTimeout(timer)
        this.pending.delete(id)
        reject(error instanceof Error ? error : new Error(String(error)))
      }
    })
  }

  /** Abort current work by killing the sidecar; it restarts on next use. */
  cancel(): void {
    this.failAll(new Error('已取消当前操作'))
    this.shutdown()
  }

  dispose(): void {
    this.shutdown()
  }
}

export const sidecar = new SidecarClient()
