import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  ArrowDown,
  Check,
  Copy,
  RotateCcw,
} from 'lucide-react'
import { MarkdownContent } from '../../shared/markdown/MarkdownContent'
import { ActionCard } from './ToolCard'
import { MerchantResultsView, type FavoriteMerchantMeta } from './MerchantResultsView'
import { SpatialItineraryCanvas } from '../spatial/SpatialItineraryCanvas'
import { FoodAgentIcon } from '../brand/FoodAgentIcon'
import { polishAssistantSummary } from '../../lib/food-text'
import { kindBadge, kindVars, resolveHue } from '../../lib/kind-color'
import type { ChatMessage } from '../../hooks/useChat'
import type {
  ResearchProfileViewV1,
  ResearchRecommendationViewV1,
} from '../../shared/contracts/research'

const VIRTUAL_THRESHOLD = 100
const VIRTUAL_ITEM_ESTIMATE = 148
const VIRTUAL_OVERSCAN = 12

const STARTER_PROMPTS = [
  {
    kind: 'xhs',
    tag: '本地老饕口碑',
    title: '成都玉林社区老火锅',
    desc: '本地人常去的巷子老店，人均 100 左右，避开网红排队店',
    prompt: '成都玉林本地人常去的老火锅，人均100左右，排队别太久，不要太甜太咸',
  },
  {
    kind: 'dianping',
    tag: '老字号早茶',
    title: '广州西关手工现蒸早茶',
    desc: '两人人均 80 以内，虾饺烧卖用料扎实、非预制半成品',
    prompt: '广州越秀或荔湾区正宗早茶，两人人均80以内，虾饺烧卖要现做扎实',
  },
  {
    kind: 'read',
    tag: '商务安静包厢',
    title: '上海静安寺本帮菜宴请',
    desc: '适合 4-6 人洽谈的安静包厢，菜品稳定不踩雷',
    prompt: '上海静安寺附近适合商务宴请的本帮菜餐厅，包厢安静不踩雷',
  },
  {
    kind: 'web',
    tag: '避开游客陷阱',
    title: '连云港海鲜排档性价比核验',
    desc: '核实明码标价与加工费评价，筛除缺斤少两差评店',
    prompt: '连云港本地人吃的海鲜店，性价比高、明码标价不宰客',
  },
]

export interface ConversationProps {
  messages: ChatMessage[]
  isLoadingSession?: boolean
  isRunning?: boolean
  mcpServiceNames?: string[]
  favorites?: string[]
  pinnedIds?: string[]
  suggestions?: string[]
  onSendPrompt: (prompt: string) => void
  onRetryTool?: (toolId: string, target?: string, runId?: string) => void
  onApproveTool?: (toolId: string) => void
  onRejectTool?: (toolId: string, markBlocked?: boolean) => void
  onRegenerateLast?: () => void
  onCopyText?: (content: string) => void
  onOpenProfile?: (
    profile: ResearchProfileViewV1 | null,
    rec: ResearchRecommendationViewV1,
  ) => void
  onAddToCompare?: (
    rec: ResearchRecommendationViewV1,
    profile?: ResearchProfileViewV1 | null,
  ) => void
  onTogglePin?: (
    rec: ResearchRecommendationViewV1,
    profile?: ResearchProfileViewV1 | null,
    fallbackId?: string,
  ) => void
  onToggleFavorite?: (recId: string, title: string, meta?: FavoriteMerchantMeta) => void
  onFollowUpShop?: (shopTitle: string) => void
  onOpenControversies?: () => void
}

/**
 * 对话流主滚动区：
 * - 用户消息：右对齐暖浅灰气泡 (`bg-surface-sunk`)
 * - AI 文字：左对齐无气泡直排
 * - 工具调用：Claude / ChatGPT 风格可折叠动作卡（执行时展开勾选框子任务列表，完成后自动折叠）
 * - 结构化结果：紧凑双列卡片 / 对比表格 / 精简列表三态自由切换
 */
export function Conversation({
  messages,
  isLoadingSession = false,
  isRunning = false,
  mcpServiceNames = [],
  favorites = [],
  pinnedIds = [],
  suggestions = [],
  onSendPrompt,
  onRetryTool,
  onApproveTool,
  onRejectTool,
  onRegenerateLast,
  onCopyText,
  onOpenProfile,
  onAddToCompare,
  onTogglePin,
  onToggleFavorite,
  onFollowUpShop,
  onOpenControversies,
}: ConversationProps) {
  const scrollContainerRef = useRef<HTMLDivElement>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const [isNearBottom, setIsNearBottom] = useState(true)
  const [scrollTop, setScrollTop] = useState(0)
  const [viewportHeight, setViewportHeight] = useState(800)

  const handleScroll = useCallback(() => {
    const el = scrollContainerRef.current
    if (!el) return
    const distanceToBottom = el.scrollHeight - el.scrollTop - el.clientHeight
    setIsNearBottom(distanceToBottom <= 88)
    if (messages.length > VIRTUAL_THRESHOLD) {
      setScrollTop(el.scrollTop)
      setViewportHeight(el.clientHeight)
    }
  }, [messages.length])

  useEffect(() => {
    const el = scrollContainerRef.current
    if (!el) return
    setViewportHeight(el.clientHeight)
  }, [])

  const lastMsg = messages[messages.length - 1]
  useEffect(() => {
    if (!isNearBottom) return
    const el = scrollContainerRef.current
    if (!el) return
    el.scrollTo({
      top: el.scrollHeight,
      behavior: lastMsg?.isStreaming ? 'auto' : 'smooth',
    })
  }, [
    messages.length,
    lastMsg?.content,
    lastMsg?.tools?.length,
    lastMsg?.recommendations?.length,
    isNearBottom,
    lastMsg?.isStreaming,
  ])

  const scrollToBottom = () => {
    const el = scrollContainerRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
    setIsNearBottom(true)
  }

  const virtualSlice = useMemo(() => {
    if (messages.length <= VIRTUAL_THRESHOLD) {
      return {
        startIndex: 0,
        endIndex: messages.length,
        topSpacer: 0,
        bottomSpacer: 0,
        visibleMessages: messages,
      }
    }
    const rawStart = Math.floor(scrollTop / VIRTUAL_ITEM_ESTIMATE) - VIRTUAL_OVERSCAN
    const startIndex = Math.max(0, rawStart)
    const visibleCount = Math.ceil(viewportHeight / VIRTUAL_ITEM_ESTIMATE) + VIRTUAL_OVERSCAN * 2
    const endIndex = Math.min(messages.length, startIndex + visibleCount)
    return {
      startIndex,
      endIndex,
      topSpacer: startIndex * VIRTUAL_ITEM_ESTIMATE,
      bottomSpacer: Math.max(0, (messages.length - endIndex) * VIRTUAL_ITEM_ESTIMATE),
      visibleMessages: messages.slice(startIndex, endIndex),
    }
  }, [messages, scrollTop, viewportHeight])

  return (
    <div className="relative flex-1 min-h-0 flex flex-col">
      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto"
      >
        <div className="mx-auto w-full max-w-[760px] px-4 sm:px-6 py-6">
          {isLoadingSession ? (
            <ConversationSkeleton />
          ) : messages.length === 0 ? (
            <EmptyWelcomeState
              mcpServiceNames={mcpServiceNames}
              onSelectPrompt={onSendPrompt}
            />
          ) : (
            <div className="space-y-5">
              {virtualSlice.topSpacer > 0 && (
                <div style={{ height: virtualSlice.topSpacer }} aria-hidden />
              )}

              {virtualSlice.visibleMessages.map((msg, localIdx) => {
                const globalIdx = virtualSlice.startIndex + localIdx
                const isLatestAssistant =
                  msg.role === 'assistant' && globalIdx === messages.length - 1

                return msg.role === 'user' ? (
                  <UserBubble
                    key={msg.id}
                    text={msg.content}
                    attachedContext={msg.attachedContext}
                  />
                ) : (
                  <AssistantBlock
                    key={msg.id}
                    message={msg}
                    isLatest={isLatestAssistant}
                    favorites={favorites}
                    pinnedIds={pinnedIds}
                    onSendPrompt={onSendPrompt}
                    onRetryTool={onRetryTool}
                    onApproveTool={onApproveTool}
                    onRejectTool={onRejectTool}
                    onRegenerate={
                      isLatestAssistant && !isRunning ? onRegenerateLast : undefined
                    }
                    onCopyText={onCopyText}
                    onOpenProfile={onOpenProfile}
                    onAddToCompare={onAddToCompare}
                    onTogglePin={onTogglePin}
                    onToggleFavorite={onToggleFavorite}
                    onFollowUpShop={onFollowUpShop}
                    onOpenControversies={onOpenControversies}
                  />
                )
              })}

              {virtualSlice.bottomSpacer > 0 && (
                <div style={{ height: virtualSlice.bottomSpacer }} aria-hidden />
              )}

              {/* 对话末尾快捷追问建议 */}
              {!isRunning && messages.length > 0 && suggestions.length > 0 && (
                <div className="pt-1 flex flex-wrap items-center gap-1.5">
                  <span className="text-[11.5px] text-text-faint mr-0.5">继续追问</span>
                  {suggestions.map((sug, idx) => (
                    <button
                      key={idx}
                      type="button"
                      onClick={() => onSendPrompt(sug)}
                      className="hover-glow rounded-full border border-line bg-surface-card px-2.5 py-1 text-[11.5px] text-text-muted hover:text-text cursor-pointer"
                    >
                      {sug}
                    </button>
                  ))}
                </div>
              )}

              <div ref={bottomRef} className="h-2" />
            </div>
          )}
        </div>
      </div>

      {/* 用户向上翻阅历史时的轻量回到底部悬浮胶囊 */}
      {!isNearBottom && messages.length > 0 && (
        <button
          type="button"
          onClick={scrollToBottom}
          className="surface-card hover-glow absolute bottom-3 left-1/2 -translate-x-1/2 inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-[11.5px] text-text-muted hover:text-text cursor-pointer z-20"
        >
          <ArrowDown className="size-3" />
          <span>回到底部</span>
        </button>
      )}
    </div>
  )
}

/** 用户消息：右对齐暖浅灰气泡 (`bg-surface-sunk`) */
function UserBubble({
  text,
  attachedContext,
}: {
  text: string
  attachedContext?: { type: 'shop' | 'controversy'; title: string } | null
}) {
  return (
    <div className="flex flex-col items-end gap-1">
      {attachedContext && (
        <span className="rounded-[6px] border border-line bg-surface-card px-2 py-0.5 text-[11px] text-text-muted">
          针对：{attachedContext.title}
        </span>
      )}
      <div className="max-w-[85%] rounded-[15px] bg-surface-sunk px-3.5 py-2 text-[13.5px] leading-relaxed text-text whitespace-pre-wrap break-words">
        {text}
      </div>
    </div>
  )
}

/** AI 回复块：左对齐，无气泡，可折叠动作卡 + 正文流式直排 + 结构化表格/紧凑卡片 */
function AssistantBlock({
  message,
  isLatest,
  favorites,
  pinnedIds = [],
  onSendPrompt,
  onRetryTool,
  onApproveTool,
  onRejectTool,
  onRegenerate,
  onCopyText,
  onOpenProfile,
  onAddToCompare,
  onTogglePin,
  onToggleFavorite,
  onFollowUpShop,
  onOpenControversies,
}: {
  message: ChatMessage
  isLatest: boolean
  favorites: string[]
  pinnedIds?: string[]
  onSendPrompt?: (prompt: string) => void
  onRetryTool?: (toolId: string, target?: string, runId?: string) => void
  onApproveTool?: (toolId: string) => void
  onRejectTool?: (toolId: string, markBlocked?: boolean) => void
  onRegenerate?: () => void
  onCopyText?: (content: string) => void
  onOpenProfile?: (
    profile: ResearchProfileViewV1 | null,
    rec: ResearchRecommendationViewV1,
  ) => void
  onAddToCompare?: (
    rec: ResearchRecommendationViewV1,
    profile?: ResearchProfileViewV1 | null,
  ) => void
  onTogglePin?: (
    rec: ResearchRecommendationViewV1,
    profile?: ResearchProfileViewV1 | null,
    fallbackId?: string,
  ) => void
  onToggleFavorite?: (recId: string, title: string, meta?: FavoriteMerchantMeta) => void
  onFollowUpShop?: (shopTitle: string) => void
  onOpenControversies?: () => void
}) {
  const [copied, setCopied] = useState(false)
  const tools = message.tools ?? []
  const recs = message.recommendations ?? []
  const profiles = message.profiles ?? []
  const controversies = message.controversies ?? []

  const displayContent = useMemo(
    () =>
      message.isStreaming
        ? message.content
        : polishAssistantSummary(message.content, recs.length > 0),
    [message.content, message.isStreaming, recs.length],
  )

  const showPlaceholderPulse =
    message.isStreaming && !message.content && tools.length === 0 && !message.error

  return (
    <div className="group/msg space-y-2.5 min-w-0">
      {/* 工具调用可折叠动作卡（执行时展开带勾选框的子任务列表，完成后自动折叠） */}
      {tools.length > 0 && (
        <ActionCard
          tools={tools}
          isStreaming={Boolean(message.isStreaming)}
          onRetry={onRetryTool}
          onRegenerate={onRegenerate}
          onApprove={onApproveTool}
          onReject={onRejectTool}
        />
      )}

      {/* 首帧到达前的极简脉冲占位 */}
      {showPlaceholderPulse && (
        <div className="flex items-center gap-2 py-1 text-[12.5px] text-text-muted">
          <FoodAgentIcon size={18} variant="mono" animated className="text-text" />
          <span>正在连接探店推理流…</span>
        </div>
      )}

      {/* AI 正文（左对齐，无气泡直排） */}
      {displayContent && (
        <div className="min-w-0 text-[13.5px] leading-relaxed text-text">
          <MarkdownContent content={displayContent} streaming={Boolean(message.isStreaming)} />
        </div>
      )}

      {/* 顶层错误块（带一键重试入口） */}
      {message.error && (
        <div className="surface-card surface-failed rounded-[var(--radius-card)] px-3.5 py-2.5 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2 min-w-0 text-[12.5px] text-fail">
            <AlertTriangle className="size-4 shrink-0" />
            <span className="truncate">{message.error}</span>
          </div>
          {onRegenerate && (
            <button
              type="button"
              onClick={onRegenerate}
              className="btn-reject shrink-0 inline-flex items-center gap-1 rounded-[7px] px-2.5 py-1 text-[11.5px] font-[480] cursor-pointer"
            >
              <RotateCcw className="size-3" />
              重试本轮
            </button>
          )}
        </div>
      )}

      {/* 空间路网轨迹与时间窗动态沙盘（仅当本轮调用了地理/出行工具时渲染） */}
      {message.spatialPlan && (
        <SpatialItineraryCanvas
          plan={message.spatialPlan}
          onSendFollowUp={!message.isStreaming ? onSendPrompt : undefined}
        />
      )}

      {/* 结构化结果视图（紧凑双列卡片 / 对比表格 / 精简列表） */}
      {recs.length > 0 && (
        <MerchantResultsView
          recommendations={recs}
          profiles={profiles}
          favorites={favorites}
          pinnedIds={pinnedIds}
          onOpenProfile={onOpenProfile}
          onAddToCompare={onAddToCompare}
          onTogglePin={onTogglePin}
          onToggleFavorite={onToggleFavorite}
          onFollowUpShop={onFollowUpShop}
        />
      )}

      {/* 口碑分歧争议提示条 */}
      {controversies.length > 0 && (
        <div className="surface-card rounded-[var(--radius-card)] px-3 py-2 flex items-center justify-between gap-3">
          <span className="text-[12px] text-text-muted">
            发现 <strong className="text-text">{controversies.length}</strong> 项食客评价分歧焦点（排队耗时 / 口味争议）
          </span>
          <button
            type="button"
            onClick={onOpenControversies}
            className="btn-reject shrink-0 rounded-[7px] px-2.5 py-1 text-[11.5px] cursor-pointer"
          >
            查阅证据
          </button>
        </div>
      )}

      {/* 消息底部轻量操作栏 */}
      {!message.isStreaming && displayContent && (
        <div
          className={`flex items-center gap-1 transition-opacity ${
            isLatest ? 'opacity-75 hover:opacity-100' : 'opacity-0 group-hover/msg:opacity-100'
          }`}
        >
          <button
            type="button"
            onClick={() => {
              onCopyText?.(displayContent)
              setCopied(true)
              setTimeout(() => setCopied(false), 1500)
            }}
            title="复制内容"
            className="inline-flex items-center gap-1 rounded-[6px] bg-transparent border-none px-1.5 py-0.5 text-[11px] text-text-faint hover:text-text cursor-pointer"
          >
            {copied ? <Check className="size-3 text-ok" /> : <Copy className="size-3" />}
            <span>{copied ? '已复制' : '复制'}</span>
          </button>

          {onRegenerate && (
            <button
              type="button"
              onClick={onRegenerate}
              title="重新生成"
              className="inline-flex items-center gap-1 rounded-[6px] bg-transparent border-none px-1.5 py-0.5 text-[11px] text-text-faint hover:text-text cursor-pointer"
            >
              <RotateCcw className="size-3" />
              <span>重试</span>
            </button>
          )}
        </div>
      )}
    </div>
  )
}

/** 空白新会话欢迎态（克制暖灰卡片） */
function EmptyWelcomeState({
  mcpServiceNames,
  onSelectPrompt,
}: {
  mcpServiceNames: string[]
  onSelectPrompt: (prompt: string) => void
}) {
  return (
    <div className="pt-8 pb-4 flex flex-col items-start">
      <div className="mb-4 flex items-center gap-3">
        <FoodAgentIcon size="lg" variant="tinted" />
        <div className="inline-flex items-center gap-2 rounded-full border border-line bg-surface-card px-3 py-1 text-[11.5px] text-text-muted">
          <span className="size-1.5 rounded-full bg-[var(--color-ok)]" />
          <span>
            {mcpServiceNames.length > 0
              ? `已连通 ${mcpServiceNames.join(' · ')} 实时探店信源`
              : '对话式多源探店核验工作台'}
          </span>
        </div>
      </div>

      <h1 className="m-0 text-[22px] font-[560] tracking-tight text-text">
        今天想核验哪里的美食口碑？
      </h1>
      <p className="mt-2 mb-6 max-w-[580px] text-[13.5px] leading-relaxed text-text-muted">
        直接用自然语言描述商圈、预算与忌口。Agent 会在对话流中逐步展示跨平台检索、食客差评核验与门店档案比对过程，过滤营销水军。
      </p>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 w-full">
        {STARTER_PROMPTS.map((item, idx) => (
          <button
            key={idx}
            type="button"
            onClick={() => onSelectPrompt(item.prompt)}
            style={kindVars(resolveHue(item.kind))}
            className="surface-card hover-glow rounded-[var(--radius-card)] p-3.5 text-left cursor-pointer flex flex-col justify-between gap-1.5"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="text-[13px] font-[520] text-text">{item.title}</span>
              <span className={`rounded-[5px] px-1.5 py-0.5 text-[10.5px] ${kindBadge}`}>
                {item.tag}
              </span>
            </div>
            <span className="text-[12px] leading-relaxed text-text-muted">{item.desc}</span>
          </button>
        ))}
      </div>
    </div>
  )
}

/** 骨架屏加载态（会话恢复时不白屏） */
function ConversationSkeleton() {
  return (
    <div className="space-y-6 py-4" aria-busy="true" aria-label="加载历史会话">
      <div className="flex justify-end">
        <div className="animate-skeleton h-10 w-56 rounded-[14px] bg-surface-sunk" />
      </div>
      <div className="space-y-2.5">
        <div className="surface-card animate-skeleton h-9 w-full rounded-[var(--radius-card)]" />
        <div className="pt-2 space-y-2">
          <div className="animate-skeleton h-3.5 w-11/12 rounded bg-surface-sunk" />
          <div className="animate-skeleton h-3.5 w-4/5 rounded bg-surface-sunk" />
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 pt-1">
          <div className="surface-card animate-skeleton h-20 rounded-[var(--radius-card)]" />
          <div className="surface-card animate-skeleton h-20 rounded-[var(--radius-card)]" />
        </div>
      </div>
    </div>
  )
}
