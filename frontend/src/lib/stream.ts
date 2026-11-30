import { getDeviceId, getTenantId } from '../api/client'

export interface SseFrame {
  id?: string
  event: string
  data: any
  raw: string
}

export interface StreamOptions {
  url: string
  onMessage: (frame: SseFrame) => void
  signal?: AbortSignal
  headers?: Record<string, string>
  reconnect?: {
    initialDelayMs?: number
    maxDelayMs?: number
    maxRetry?: number
  }
}

function safeIdentityHeaders(): Record<string, string> {
  try {
    return {
      'X-User-Id': getTenantId(),
      'X-Device-Id': getDeviceId(),
    }
  } catch {
    return {
      'X-Device-Id': 'browser-session',
    }
  }
}

const TERMINAL_EVENTS = new Set(['done', 'error'])

/**
 * 对话流专用 SSE 客户端（GET + text/event-stream，指数退避自动重连）
 *
 * 关键防坑设计：
 * 1. 仅使用 GET 请求建立 SSE，携带 Last-Event-ID 支持断线续传。
 * 2. 兼容 `\r\n\r\n`（sse-starlette 默认）与 `\n\n` 帧分隔符。
 * 3. 收到首帧立即重置 `attempt = 0`，避免长连接中途偶发断网误触发上限。
 * 4. 收到 `[DONE]` 或终态 `done` / `error` 事件立即干净退出，不再无意义重连。
 */
export async function streamChat({
  url,
  onMessage,
  signal,
  headers = {},
  reconnect = {},
}: StreamOptions): Promise<void> {
  const {
    initialDelayMs = 1000,
    maxDelayMs = 10_000,
    maxRetry = 10,
  } = reconnect

  let attempt = 0
  let lastEventId: string | undefined

  while (attempt <= maxRetry) {
    let gotFirstFrame = false

    try {
      const reqHeaders: Record<string, string> = {
        Accept: 'text/event-stream',
        'Cache-Control': 'no-cache',
        ...safeIdentityHeaders(),
        ...headers,
      }
      if (lastEventId) {
        reqHeaders['Last-Event-ID'] = lastEventId
      }

      const res = await fetch(url, {
        method: 'GET',
        headers: reqHeaders,
        signal,
      })

      if (res.status === 429) {
        throw new Error('RATE_LIMIT')
      }
      if (res.status === 404) {
        throw new Error('SESSION_NOT_FOUND')
      }
      if (!res.ok || !res.body) {
        throw new Error(`HTTP ${res.status}`)
      }

      const reader = res.body.getReader()
      const decoder = new TextDecoder('utf-8')
      let buf = ''

      try {
        while (true) {
          const { done, value } = await reader.read()
          if (done) break

          buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n')
          const frames = buf.split('\n\n')
          buf = frames.pop() ?? ''

          for (const rawFrame of frames) {
            const trimmedFrame = rawFrame.trim()
            if (!trimmedFrame || trimmedFrame.startsWith(':')) continue

            let eventName = 'message'
            let frameId: string | undefined
            const dataLines: string[] = []

            for (const line of rawFrame.split('\n')) {
              if (line.startsWith('id:')) {
                frameId = line.slice(3).trim()
              } else if (line.startsWith('event:')) {
                eventName = line.slice(6).trim()
              } else if (line.startsWith('data:')) {
                const content = line.slice(5)
                dataLines.push(content.startsWith(' ') ? content.slice(1) : content)
              }
            }

            if (frameId) {
              lastEventId = frameId
            }

            if (dataLines.length === 0) continue
            const rawPayload = dataLines.join('\n')

            if (rawPayload === '[DONE]') {
              return
            }

            if (!gotFirstFrame) {
              gotFirstFrame = true
              attempt = 0
            }

            let parsed: any = rawPayload
            try {
              parsed = JSON.parse(rawPayload)
            } catch {
              // 允许纯字符串文本增量帧
            }

            if (eventName === 'message' && parsed && typeof parsed === 'object' && typeof parsed.type === 'string') {
              eventName = parsed.type
            }

            onMessage({
              id: frameId,
              event: eventName,
              data: parsed,
              raw: rawPayload,
            })

            if (TERMINAL_EVENTS.has(eventName)) {
              return
            }
          }
        }
      } finally {
        reader.releaseLock()
      }

      throw new Error('STREAM_ENDED')
    } catch (err: any) {
      if (signal?.aborted || err?.name === 'AbortError') {
        return
      }
      if (err?.message === 'RATE_LIMIT' || err?.message === 'SESSION_NOT_FOUND') {
        throw err
      }

      attempt += 1
      if (attempt > maxRetry) {
        throw err
      }

      const delay = Math.min(initialDelayMs * 2 ** (attempt - 1), maxDelayMs)
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(resolve, delay)
        if (signal) {
          signal.addEventListener(
            'abort',
            () => {
              clearTimeout(timer)
              reject(new DOMException('Aborted', 'AbortError'))
            },
            { once: true },
          )
        }
      }).catch((abortErr) => {
        if (abortErr?.name === 'AbortError') return
        throw abortErr
      })

      if (signal?.aborted) return
    }
  }
}
