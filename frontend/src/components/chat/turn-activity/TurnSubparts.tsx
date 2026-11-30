import { ChevronRight, RotateCcw } from 'lucide-react'
import { kindBadge, kindText, kindVars } from '../../../lib/kind-color'
import {
  BackgroundRunningIcon,
  KindFilledIcon,
  RunningSpinnerIcon,
} from './TurnIcons'

export interface HeaderToolGlyph {
  kind: string
  name?: string
  hue: string
}

export interface TurnCardHeaderProps {
  open: boolean
  onToggle: () => void
  onRegenerate?: () => void
  activeKind?: string
  activeName?: string
  distinctTools?: HeaderToolGlyph[]
  isRunning?: boolean
  isWaitingAsk?: boolean
  hasFailure?: boolean
  title: string
  metaText?: string | null
}

/**
 * 对应 `TurnCardHeader`（无外层卡片框纯内联形态 + 按工具类型区分图标）：
 * - 运行态：展示当前正在执行工具的专属类型图标 + 旋转弧环
 * - 折叠完成态（多工具类型）：展示紧凑叠排的各类型工具瓷砖组（一眼分辨本轮调用了哪些类型工具）
 * - 展开态或单工具态：展示主类型瓷砖图标，竖引导线从其正下方中心延伸
 */
export function TurnCardHeader({
  open,
  onToggle,
  onRegenerate,
  activeKind = 'web',
  activeName,
  distinctTools = [],
  isRunning = false,
  isWaitingAsk = false,
  hasFailure = false,
  title,
  metaText,
}: TurnCardHeaderProps) {
  const showCollapsedStack = !open && !isRunning && !hasFailure && distinctTools.length >= 2

  return (
    <div className="inline-flex max-w-full items-center gap-1.5">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="group/th inline-flex min-w-0 max-w-full items-center gap-2 rounded-[7px] bg-transparent hover:bg-surface-sunk/70 border-none px-1.5 py-1 -ml-1.5 text-left cursor-pointer select-none transition-colors"
      >
        {showCollapsedStack ? (
          <span className="inline-flex shrink-0 items-center -space-x-1">
            {distinctTools.slice(0, 4).map((item, idx) => (
              <span
                key={`${item.kind}_${item.name || idx}`}
                style={kindVars(item.hue)}
                className={`inline-flex size-[19px] items-center justify-center rounded-[5.5px] ring-[1.5px] ring-surface ${kindBadge}`}
              >
                <KindFilledIcon kind={item.kind} name={item.name} className="size-2.5" />
              </span>
            ))}
          </span>
        ) : (
          <span
            className={`relative inline-flex size-5 shrink-0 items-center justify-center rounded-[6px] ${
              hasFailure ? 'bg-fail/12 text-fail' : kindBadge
            }`}
          >
            <KindFilledIcon
              kind={isWaitingAsk ? 'approval' : activeKind}
              name={isWaitingAsk ? undefined : activeName}
              className="size-3"
            />
            {isRunning && !isWaitingAsk && (
              <span className={`pointer-events-none absolute -inset-[2px] ${kindText}`}>
                {activeName === 'Background task' ? (
                  <BackgroundRunningIcon className="size-[24px]" />
                ) : (
                  <RunningSpinnerIcon className="size-[24px]" />
                )}
              </span>
            )}
          </span>
        )}

        <span
          className={`truncate text-[12.5px] leading-snug ${
            hasFailure
              ? 'font-[520] text-fail'
              : isRunning
                ? 'font-[520] text-shimmer'
                : 'font-[480] text-text-muted group-hover/th:text-text'
          }`}
        >
          {title}
        </span>

        {metaText && (
          <span className="shrink-0 font-mono text-[11px] text-text-faint">
            {metaText}
          </span>
        )}

        <ChevronRight
          className={`size-3.5 shrink-0 text-text-faint group-hover/th:text-text transition-transform duration-150 ${
            open ? 'rotate-90' : ''
          }`}
        />
      </button>

      {!isRunning && onRegenerate && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            onRegenerate()
          }}
          title="重新采集最新评论并核验"
          className="shrink-0 inline-flex items-center gap-1 rounded-[6px] border border-line/70 bg-surface-card hover:bg-surface-sunk px-2 py-0.5 text-[11px] text-text-muted hover:text-text cursor-pointer transition-colors"
        >
          <RotateCcw className="size-2.5" />
          <span>重新采集</span>
        </button>
      )}
    </div>
  )
}

/**
 * 对应 `CardMediaGallery`：当工具产出截图或证据图集时内联展示缩略图条
 */
export function CardMediaGallery({
  media,
}: {
  media?: Array<{ url: string; caption?: string }>
}) {
  if (!Array.isArray(media) || media.length === 0) return null

  return (
    <div className="starting-enter ml-6 mt-1.5 flex flex-wrap gap-2">
      {media.map((item, idx) => (
        <a
          key={`${item.url}_${idx}`}
          href={item.url}
          target="_blank"
          rel="noreferrer"
          className="block overflow-hidden rounded-[7px] border border-line hover:opacity-90 transition-opacity"
        >
          <img
            src={item.url}
            alt={item.caption || `证据截图 ${idx + 1}`}
            className="h-16 w-24 object-cover block"
          />
        </a>
      ))}
    </div>
  )
}

/**
 * 对应 `ProjectResultBar`：回合结束时的紧凑单行内联总结条（使用 `oklab` 派生浅徽章色，无厚重白卡片外框）
 */
export function ProjectResultBar({
  summary,
  metrics,
}: {
  summary: string
  metrics?: string[]
}) {
  if (!summary && (!metrics || metrics.length === 0)) return null

  return (
    <div className="starting-enter pt-0.5 flex flex-wrap items-center gap-1.5 text-[11.5px]">
      {summary && (
        <span className={`rounded-[5px] px-1.5 py-0.5 font-[480] ${kindBadge}`}>
          {summary}
        </span>
      )}
      {metrics?.map((m, idx) => (
        <span
          key={idx}
          className="rounded-[5px] bg-surface-sunk px-1.5 py-0.5 font-mono text-[11px] text-text-muted"
        >
          {m}
        </span>
      ))}
    </div>
  )
}
