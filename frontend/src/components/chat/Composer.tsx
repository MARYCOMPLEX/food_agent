import { forwardRef, useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react'
import { EditorContent, useEditor } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import Placeholder from '@tiptap/extension-placeholder'
import Mention from '@tiptap/extension-mention'
import { ArrowUp, AtSign, FileText, Slash, Sparkles, Square, X } from 'lucide-react'

export interface MentionItem {
  id: string
  label: string
  category: 'connector' | 'shop' | 'context'
  subtitle?: string
}

export interface SlashCommandItem {
  id: string
  command: string
  label: string
  description: string
  /** 若提供 template，则插入模板文本；否则触发 onSlashCommand 回调 */
  template?: string
}

export interface TextAttachment {
  id: string
  label: string
  content: string
}

export interface ComposerHandle {
  focus: () => void
  clear: () => void
  insertMention: (item: { id: string; label: string }) => void
  setText: (text: string) => void
}

export interface ComposerProps {
  onSend: (text: string, meta?: { mentions: string[]; attachments: TextAttachment[] }) => void
  onStop?: () => void
  onSlashCommand?: (commandId: string) => void
  isRunning?: boolean
  placeholder?: string
  ghostSuggestion?: string
  mentionCandidates?: MentionItem[]
  attachedContext?: { type: 'shop' | 'controversy'; title: string } | null
  onClearAttachedContext?: () => void
  connectorSummary?: {
    label: string
    tone: 'ok' | 'wait' | 'muted'
    onClick?: () => void
  }
}

const DEFAULT_SLASH_COMMANDS: SlashCommandItem[] = [
  {
    id: 'deep',
    command: '/deep',
    label: '深度多源核验',
    description: '交叉比对小红书评论与大众点评门店事实，过滤水军与营销号',
    template: '请开启深度多源交叉核验模式，重点筛查真实食客差评与排队实况：',
  },
  {
    id: 'approval-demo',
    command: '/approval-demo',
    label: '高风险工具审批演示',
    description: '演示工具调用卡片的 4 态流转与高风险操作审批（允许绿实心 / 拒绝白描边）',
  },
  {
    id: 'compare',
    command: '/compare',
    label: '打开餐厅对比矩阵',
    description: '横向对比已加入候选池的餐厅人均、必点菜与避坑项',
  },
  {
    id: 'inspector',
    command: '/inspector',
    label: '打开证据与争议检查器',
    description: '抽屉式查阅原始食客评论证据链与口碑分歧焦点',
  },
  {
    id: 'new',
    command: '/new',
    label: '新建空白对话',
    description: '开启一个全新的美食调研会话',
  },
  {
    id: 'theme',
    command: '/theme',
    label: '切换浅色 / 深色模式',
    description: '在暖白浅色与暖灰深色界面间切换',
  },
]

const StyledMention = Mention.extend({
  renderText({ node }) {
    return `@${node.attrs.label ?? node.attrs.id}`
  },
}).configure({
  HTMLAttributes: {
    class: 'mention-pill',
  },
})

export const Composer = forwardRef<ComposerHandle, ComposerProps>(function Composer(
  {
    onSend,
    onStop,
    onSlashCommand,
    isRunning = false,
    placeholder = '描述你想找的美食、商圈或追问细节…（@提及数据源/商户，/调出命令）',
    ghostSuggestion = '上海静安寺附近人均150以内本地人常去的本帮菜老店',
    mentionCandidates = [],
    attachedContext,
    onClearAttachedContext,
    connectorSummary,
  },
  ref,
) {
  const [textValue, setTextValue] = useState('')
  const [attachments, setAttachments] = useState<TextAttachment[]>([])
  const [activeMenu, setActiveMenu] = useState<'mention' | 'slash' | null>(null)
  const [menuQuery, setMenuQuery] = useState('')
  const [menuTriggerPos, setMenuTriggerPos] = useState<number | null>(null)
  const [selectedIndex, setSelectedIndex] = useState(0)

  // 用 ref 保存最新状态以便 ProseMirror editorProps 闭包同步读取
  const stateRef = useRef({
    isRunning,
    activeMenu,
    selectedIndex,
    attachments,
    ghostSuggestion,
  })

  const filteredMentions = useMemo(() => {
    const q = menuQuery.trim().toLowerCase()
    if (!q) return mentionCandidates.slice(0, 8)
    return mentionCandidates
      .filter(
        (m) =>
          m.label.toLowerCase().includes(q) ||
          (m.subtitle && m.subtitle.toLowerCase().includes(q)),
      )
      .slice(0, 8)
  }, [mentionCandidates, menuQuery])

  const filteredCommands = useMemo(() => {
    const q = menuQuery.trim().toLowerCase()
    if (!q) return DEFAULT_SLASH_COMMANDS
    return DEFAULT_SLASH_COMMANDS.filter(
      (c) =>
        c.command.toLowerCase().includes(q) ||
        c.label.toLowerCase().includes(q),
    )
  }, [menuQuery])

  const menuRef = useRef({
    filteredMentions,
    filteredCommands,
    menuTriggerPos,
  })
  menuRef.current = { filteredMentions, filteredCommands, menuTriggerPos }
  stateRef.current = {
    isRunning,
    activeMenu,
    selectedIndex,
    attachments,
    ghostSuggestion,
  }

  const closeMenu = useCallback(() => {
    setActiveMenu(null)
    setMenuQuery('')
    setMenuTriggerPos(null)
    setSelectedIndex(0)
  }, [])

  const extractDocContent = useCallback((ed: ReturnType<typeof useEditor>) => {
    if (!ed) return { text: '', mentions: [] as string[] }
    const mentions: string[] = []
    ed.state.doc.descendants((node) => {
      if (node.type.name === 'mention') {
        const label = node.attrs.label || node.attrs.id
        if (label) mentions.push(String(label))
      }
    })
    const text = ed.getText({ blockSeparator: '\n' }).trim()
    return { text, mentions }
  }, [])

  const submitRef = useRef<() => void>(() => {})
  const applyMenuSelectionRef = useRef<(idx: number) => boolean>(() => false)

  const editor = useEditor({
    extensions: [
      StarterKit.configure({
        heading: false,
        codeBlock: false,
        blockquote: false,
        horizontalRule: false,
      }),
      Placeholder.configure({
        placeholder,
      }),
      StyledMention,
    ],
    // 必须显式关闭同步首帧渲染，避免 SSR / React 19 StrictMode 双挂载异常
    immediatelyRender: false,
    editable: true,
    onUpdate({ editor: ed }) {
      const currentText = ed.getText({ blockSeparator: '\n' })
      setTextValue(currentText)

      // 实时检测光标前的 `@query` 或 `/query` 触发词
      const { from, empty } = ed.state.selection
      if (!empty) {
        closeMenu()
        return
      }
      const $from = ed.state.doc.resolve(from)
      const textBefore = $from.parent.textBetween(0, $from.parentOffset, undefined, '\ufffc')

      const mentionMatch = /(?:^|\s)@([^\s@/]{0,24})$/.exec(textBefore)
      if (mentionMatch) {
        const q = mentionMatch[1] ?? ''
        const triggerOffset = from - q.length - 1
        setActiveMenu('mention')
        setMenuQuery(q)
        setMenuTriggerPos(triggerOffset)
        setSelectedIndex(0)
        return
      }

      const slashMatch = /(?:^|\s)\/([^\s@/]{0,24})$/.exec(textBefore)
      if (slashMatch && $from.parentOffset === textBefore.length) {
        const q = slashMatch[1] ?? ''
        const triggerOffset = from - q.length - 1
        setActiveMenu('slash')
        setMenuQuery(q)
        setMenuTriggerPos(triggerOffset)
        setSelectedIndex(0)
        return
      }

      closeMenu()
    },
    editorProps: {
      attributes: {
        class: 'prose-none outline-none min-h-[26px]',
        'aria-label': '对话输入框',
      },
      handleKeyDown(view, event) {
        // ① 中文/日文输入法组字保护：组字过程中按 Enter 是选词上屏，绝不能发送！
        if (event.isComposing || (view as any).composing || event.keyCode === 229) {
          return false
        }

        const { activeMenu: menu, selectedIndex: selIdx, isRunning: running, ghostSuggestion: ghost } =
          stateRef.current

        // ② 菜单打开时的键盘导航（ArrowUp / ArrowDown / Enter / Tab / Escape）
        if (menu) {
          const listLen =
            menu === 'mention'
              ? menuRef.current.filteredMentions.length
              : menuRef.current.filteredCommands.length

          if (event.key === 'Escape') {
            event.preventDefault()
            closeMenu()
            return true
          }
          if (listLen > 0) {
            if (event.key === 'ArrowDown') {
              event.preventDefault()
              setSelectedIndex((prev) => (prev + 1) % listLen)
              return true
            }
            if (event.key === 'ArrowUp') {
              event.preventDefault()
              setSelectedIndex((prev) => (prev - 1 + listLen) % listLen)
              return true
            }
            if (event.key === 'Enter' || event.key === 'Tab') {
              event.preventDefault()
              return applyMenuSelectionRef.current(selIdx)
            }
          }
        }

        // ③ Tab 接受 AI inline 建议（输入框为空时）
        if (
          event.key === 'Tab' &&
          !event.shiftKey &&
          view.state.doc.textContent.trim().length === 0 &&
          ghost
        ) {
          event.preventDefault()
          view.dispatch(view.state.tr.insertText(ghost))
          return true
        }

        // ④ Enter 发送，Shift+Enter 换行
        if (event.key === 'Enter' && !event.shiftKey && !event.metaKey && !event.ctrlKey) {
          event.preventDefault()
          if (!running) {
            submitRef.current()
          }
          return true
        }

        return false
      },
      handlePaste(_view, event) {
        // ⑤ 长文本粘贴（> 2000 字符）自动转为结构化附件芯片，不塞爆输入框
        const pasted = event.clipboardData?.getData('text/plain') ?? ''
        if (pasted.length > 2000) {
          event.preventDefault()
          setAttachments((prev) => [
            ...prev,
            {
              id: `att_${Date.now()}_${prev.length + 1}`,
              label: `长文本片段 (${pasted.length.toLocaleString()} 字)`,
              content: pasted,
            },
          ])
          return true
        }
        return false
      },
    },
  })

  // 动态同步 placeholder
  useEffect(() => {
    if (!editor) return
    const ext = editor.extensionManager.extensions.find((e) => e.name === 'placeholder')
    if (ext && ext.options) {
      ext.options.placeholder = placeholder
      editor.view.dispatch(editor.state.tr)
    }
  }, [editor, placeholder])

  const applyMentionItem = useCallback(
    (item: MentionItem) => {
      if (!editor) return false
      const fromPos = menuRef.current.menuTriggerPos
      const toPos = editor.state.selection.from
      const chain = editor.chain().focus()
      if (typeof fromPos === 'number' && fromPos >= 0 && fromPos <= toPos) {
        chain.deleteRange({ from: fromPos, to: toPos })
      }
      chain
        .insertContent([
          {
            type: 'mention',
            attrs: { id: item.id, label: item.label },
          },
          { type: 'text', text: ' ' },
        ])
        .run()
      closeMenu()
      return true
    },
    [editor, closeMenu],
  )

  const applySlashItem = useCallback(
    (item: SlashCommandItem) => {
      if (!editor) return false
      const fromPos = menuRef.current.menuTriggerPos
      const toPos = editor.state.selection.from
      if (typeof fromPos === 'number' && fromPos >= 0 && fromPos <= toPos) {
        editor.chain().focus().deleteRange({ from: fromPos, to: toPos }).run()
      }
      closeMenu()
      if (item.template) {
        editor.chain().focus().insertContent(item.template).run()
      } else {
        onSlashCommand?.(item.id)
      }
      return true
    },
    [editor, closeMenu, onSlashCommand],
  )

  applyMenuSelectionRef.current = (idx: number) => {
    if (stateRef.current.activeMenu === 'mention') {
      const target = menuRef.current.filteredMentions[idx]
      if (target) return applyMentionItem(target)
    } else if (stateRef.current.activeMenu === 'slash') {
      const target = menuRef.current.filteredCommands[idx]
      if (target) return applySlashItem(target)
    }
    return false
  }

  const handleSubmit = useCallback(() => {
    if (!editor || isRunning) return
    const { text, mentions } = extractDocContent(editor)
    const hasAttachment = attachments.length > 0
    if (!text && !hasAttachment) return

    const attachmentPrefix = attachments
      .map((a, idx) => `[附件${idx + 1} · ${a.label}]\n${a.content}`)
      .join('\n\n')
    const combinedText = [attachmentPrefix, text].filter(Boolean).join('\n\n')

    // 清空内容但保留编辑器焦点（禁止 blur，支持连续输入）
    editor.commands.clearContent(true)
    editor.commands.focus('end')
    setTextValue('')
    setAttachments([])
    closeMenu()

    onSend(combinedText, { mentions, attachments })
  }, [editor, isRunning, extractDocContent, attachments, closeMenu, onSend])

  submitRef.current = handleSubmit

  useImperativeHandle(
    ref,
    () => ({
      focus: () => {
        editor?.commands.focus('end')
      },
      clear: () => {
        editor?.commands.clearContent(true)
        setTextValue('')
        setAttachments([])
        closeMenu()
      },
      insertMention: (item) => {
        if (!editor) return
        editor
          .chain()
          .focus('end')
          .insertContent([
            { type: 'mention', attrs: { id: item.id, label: item.label } },
            { type: 'text', text: ' ' },
          ])
          .run()
      },
      setText: (txt: string) => {
        if (!editor) return
        editor.commands.setContent(txt)
        editor.commands.focus('end')
      },
    }),
    [editor],
  )

  const openTriggerManually = (trigger: '@' | '/') => {
    if (!editor) return
    editor.chain().focus('end').insertContent(trigger).run()
  }

  const canSend = (textValue.trim().length > 0 || attachments.length > 0) && !isRunning

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault()
        handleSubmit()
      }}
      className="relative mx-auto w-full max-w-[760px] px-4 sm:px-6 pb-6 pt-2 shrink-0"
    >
      {/* ---------- 浮动 @ 提及 / 命令菜单 (Esc 关闭) ---------- */}
      {activeMenu === 'mention' && filteredMentions.length > 0 && (
        <div
          role="listbox"
          aria-label="提及菜单"
          className="surface-card absolute bottom-full left-4 sm:left-6 right-4 sm:right-6 mb-2 max-h-[240px] overflow-y-auto rounded-[var(--radius-panel)] p-1.5 z-30"
        >
          <div className="px-2.5 py-1 text-[10.5px] font-[480] text-text-faint flex items-center justify-between">
            <span>@ 提及数据源或候选商户</span>
            <span className="font-mono">↑↓ 选择 · Enter 插入 · Esc 关闭</span>
          </div>
          {filteredMentions.map((item, idx) => {
            const active = idx === selectedIndex
            return (
              <button
                key={item.id}
                type="button"
                onMouseDown={(e) => {
                  e.preventDefault()
                  applyMentionItem(item)
                }}
                onMouseEnter={() => setSelectedIndex(idx)}
                className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left border-none cursor-pointer transition-colors ${
                  active ? 'bg-surface-sunk text-text' : 'bg-transparent text-text'
                }`}
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span className="inline-flex size-5 shrink-0 items-center justify-center rounded-[5px] bg-surface-sunk text-[11px] font-mono text-text-muted">
                    @
                  </span>
                  <span className="truncate text-[12.5px] font-[480]">{item.label}</span>
                </div>
                {item.subtitle && (
                  <span className="truncate text-[11px] text-text-faint">{item.subtitle}</span>
                )}
              </button>
            )
          })}
        </div>
      )}

      {activeMenu === 'slash' && filteredCommands.length > 0 && (
        <div
          role="listbox"
          aria-label="命令菜单"
          className="surface-card absolute bottom-full left-4 sm:left-6 right-4 sm:right-6 mb-2 max-h-[256px] overflow-y-auto rounded-[var(--radius-panel)] p-1.5 z-30"
        >
          <div className="px-2.5 py-1 text-[10.5px] font-[480] text-text-faint flex items-center justify-between">
            <span>/ 快捷指令</span>
            <span className="font-mono">↑↓ 选择 · Enter 执行 · Esc 关闭</span>
          </div>
          {filteredCommands.map((cmd, idx) => {
            const active = idx === selectedIndex
            return (
              <button
                key={cmd.id}
                type="button"
                onMouseDown={(e) => {
                  e.preventDefault()
                  applySlashItem(cmd)
                }}
                onMouseEnter={() => setSelectedIndex(idx)}
                className={`flex w-full items-center justify-between gap-3 rounded-[8px] px-2.5 py-1.5 text-left border-none cursor-pointer transition-colors ${
                  active ? 'bg-surface-sunk text-text' : 'bg-transparent text-text'
                }`}
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span className="shrink-0 rounded-[5px] border border-line bg-surface-card px-1.5 py-0.5 font-mono text-[11px] text-text">
                    {cmd.command}
                  </span>
                  <span className="truncate text-[12.5px] font-[480]">{cmd.label}</span>
                </div>
                <span className="hidden sm:inline truncate text-[11px] text-text-faint max-w-[52%]">
                  {cmd.description}
                </span>
              </button>
            )
          })}
        </div>
      )}

      {/* ---------- 输入框主体：最小高 56px，最大高 200px，圆角 16px ---------- */}
      <div
        onClick={() => editor?.commands.focus()}
        className="surface-card focus-within-subtle min-h-[56px] max-h-[200px] flex flex-col justify-between rounded-[var(--radius-input)] px-3.5 py-2.5 cursor-text transition-shadow"
      >
        {/* 上下文标签 & >2000字长文本自动转化的附件芯片 */}
        {(attachedContext || attachments.length > 0) && (
          <div className="mb-1.5 flex flex-wrap items-center gap-1.5">
            {attachedContext && (
              <span className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-surface-sunk px-2 py-0.5 text-[11.5px] text-text">
                <Sparkles className="size-3 text-run" />
                <span>追问：{attachedContext.title}</span>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    onClearAttachedContext?.()
                  }}
                  className="ml-0.5 inline-flex items-center justify-center bg-transparent border-none p-0 text-text-faint hover:text-text cursor-pointer"
                >
                  <X className="size-3" />
                </button>
              </span>
            )}

            {attachments.map((att) => (
              <span
                key={att.id}
                className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-surface-sunk px-2 py-0.5 text-[11.5px] text-text"
              >
                <FileText className="size-3 text-text-muted" />
                <span>{att.label}</span>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    setAttachments((prev) => prev.filter((x) => x.id !== att.id))
                  }}
                  className="ml-0.5 inline-flex items-center justify-center bg-transparent border-none p-0 text-text-faint hover:text-text cursor-pointer"
                >
                  <X className="size-3" />
                </button>
              </span>
            ))}
          </div>
        )}

        {/* Tiptap ProseMirror 编辑区 */}
        <div className="composer-tiptap flex-1 min-h-[26px] overflow-y-auto">
          <EditorContent editor={editor} />
        </div>

        {/* 底部工具条 */}
        <div className="mt-2 flex items-center justify-between gap-2 pt-1">
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                openTriggerManually('@')
              }}
              className="hover-glow inline-flex items-center gap-1 rounded-[7px] border border-line bg-surface-sunk px-2 py-0.5 text-[11.5px] text-text-muted hover:text-text cursor-pointer"
            >
              <AtSign className="size-3" />
              <span>提及</span>
            </button>

            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                openTriggerManually('/')
              }}
              className="hover-glow inline-flex items-center gap-1 rounded-[7px] border border-line bg-surface-sunk px-2 py-0.5 text-[11.5px] text-text-muted hover:text-text cursor-pointer"
            >
              <Slash className="size-3" />
              <span>命令</span>
            </button>

            {connectorSummary && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation()
                  connectorSummary.onClick?.()
                }}
                className="hidden sm:inline-flex items-center gap-1.5 rounded-[7px] border border-line bg-transparent px-2 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer"
              >
                <span
                  className={`size-1.5 rounded-full ${
                    connectorSummary.tone === 'ok'
                      ? 'bg-[var(--color-ok)]'
                      : connectorSummary.tone === 'wait'
                        ? 'bg-[var(--color-wait)]'
                        : 'bg-[var(--color-text-faint)]'
                  }`}
                />
                <span className="truncate max-w-[230px]">{connectorSummary.label}</span>
              </button>
            )}
          </div>

          {/* 发送 / 停止按钮 */}
          {isRunning ? (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                onStop?.()
              }}
              title="停止生成"
              aria-label="停止生成"
              className="btn-primary inline-flex size-7 shrink-0 items-center justify-center rounded-full border-none cursor-pointer"
            >
              <Square className="size-3 fill-current" />
            </button>
          ) : (
            <button
              type="submit"
              disabled={!canSend}
              title="发送消息 (Enter)"
              aria-label="发送消息"
              className="btn-primary inline-flex size-7 shrink-0 items-center justify-center rounded-full border-none cursor-pointer"
            >
              <ArrowUp className="size-3.5 stroke-[2.25]" />
            </button>
          )}
        </div>
      </div>

      <p className="mt-1.5 mb-0 text-center text-[11px] text-text-faint select-none">
        Enter 发送 · Shift+Enter 换行 · Tab 采纳示例 · @ 提及数据源 · / 快捷命令
      </p>
    </form>
  )
})
