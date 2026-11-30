import { describe, expect, it, vi } from 'vitest'
import { streamChat, type SseFrame } from '../stream'

function makeReadableStream(chunks: string[]) {
  const encoder = new TextEncoder()
  let index = 0
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (index < chunks.length) {
        controller.enqueue(encoder.encode(chunks[index]!))
        index += 1
      } else {
        controller.close()
      }
    },
  })
}

describe('streamChat SSE client', () => {
  it('parses CRLF sse-starlette frames and stops cleanly on done event', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      body: makeReadableStream([
        'id: 1-0\r\nevent: chunk\r\ndata: {"text":"你"}\r\n\r\n',
        'id: 1-1\r\nevent: chunk\r\ndata: {"text":"好"}\r\n\r\nid: 1-2\r\nevent: done\r\ndata: {"message":"完成"}\r\n\r\n',
      ]),
    })
    vi.stubGlobal('fetch', fetchMock)

    const frames: SseFrame[] = []
    await streamChat({
      url: '/v1/search/stream/test-session',
      onMessage: (f) => frames.push(f),
    })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(frames.map((f) => f.event)).toEqual(['chunk', 'chunk', 'done'])
    expect(frames[0]?.data).toEqual({ text: '你' })
    expect(frames[1]?.data).toEqual({ text: '好' })
    vi.unstubAllGlobals()
  })

  it('stops cleanly on [DONE] frame without reconnecting', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      body: makeReadableStream([
        'data: {"type":"text_delta","delta":"Hello"}\n\n',
        'data: [DONE]\n\n',
      ]),
    })
    vi.stubGlobal('fetch', fetchMock)

    const frames: SseFrame[] = []
    await streamChat({
      url: '/v1/search/stream/done-test',
      onMessage: (f) => frames.push(f),
    })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(frames).toHaveLength(1)
    expect(frames[0]?.event).toBe('text_delta')
    vi.unstubAllGlobals()
  })
})
