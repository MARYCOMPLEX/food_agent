import { useEffect, useMemo, useRef } from 'react'
import { attachCursor } from './attachCursor'
import { renderMarkdown } from './renderMarkdown'
import './markdown.css'

export interface MarkdownContentProps {
  /** markdown 源文本（来自后端 summary / SSE chunk 累积） */
  content: string
  /** 是否正在流式输出，为 true 时在末尾追加打字机光标 */
  streaming?: boolean
  /** 正文字号，默认 13.5 */
  fontSize?: number
}

/**
 * 渲染助手回复的 Markdown 正文（左对齐无气泡，代码块支持横向滚动 + hover 复制按钮）。
 */
export function MarkdownContent({ content, streaming = false, fontSize = 13.5 }: MarkdownContentProps) {
  const containerRef = useRef<HTMLDivElement>(null)

  const html = useMemo(() => {
    const rendered = renderMarkdown(content)
    return streaming ? attachCursor(rendered) : rendered
  }, [content, streaming])

  // 为所有代码块挂载横向滚动容器与 hover 才出现的复制按钮
  useEffect(() => {
    const root = containerRef.current
    if (!root) return
    const pres = Array.from(root.querySelectorAll('pre'))
    for (const pre of pres) {
      if (pre.parentElement?.classList.contains('md-code-wrap')) continue
      const wrap = document.createElement('div')
      wrap.className = 'md-code-wrap'
      pre.parentNode?.insertBefore(wrap, pre)
      wrap.appendChild(pre)

      const btn = document.createElement('button')
      btn.type = 'button'
      btn.className = 'md-code-copy-btn'
      btn.textContent = '复制'
      btn.onclick = (e) => {
        e.stopPropagation()
        const codeText = pre.querySelector('code')?.textContent ?? pre.textContent ?? ''
        navigator.clipboard?.writeText(codeText).then(() => {
          btn.textContent = '已复制'
          setTimeout(() => {
            btn.textContent = '复制'
          }, 1400)
        })
      }
      wrap.appendChild(btn)
    }
  }, [html])

  return (
    <div
      ref={containerRef}
      className="md-content"
      style={{ fontSize, lineHeight: 1.72 }}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  )
}
