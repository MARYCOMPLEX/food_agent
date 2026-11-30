import { useState } from 'react'
import { motion } from 'motion/react'
import { Code2, Copy } from 'lucide-react'
import { kindBadge, kindSolid, kindVars, resolveHue } from '../../../lib/kind-color'
import { KindFilledIcon, KindStatusTile } from './TurnIcons'
import { ActivityDescription, type ResultStatus } from './ActivityDescription'
import { TasksList, type TaskListItem } from './TasksList'
import { CardMediaGallery } from './TurnSubparts'
import {
  HITL_CATEGORY_LABELS,
  type ApprovalPreference,
  type HitlCategory,
} from './toolApprovalPrefs'

export type ToolStatus = 'spawning' | 'running' | 'completed' | 'failed'

export interface ActivityToolItem {
  id: string
  name: string
  kind: string
  hue?: string
  label: string
  target?: string
  status: ToolStatus
  resultStatus?: ResultStatus
  args?: unknown
  result?: unknown
  error?: string
  startedAt?: number
  completedAt?: number
  runId?: string
  run_id?: string
  requiresApproval?: boolean
  approval?: ApprovalPreference
  approvalStatus?: 'pending' | 'approved' | 'rejected' | 'blocked'
  hitlCategory?: HitlCategory
  riskReason?: string
  tasks?: TaskListItem[]
  media?: Array<{ url: string; caption?: string }>
}

function cleanLabel(text: string): string {
  return text.replace(/\.{2,}$/, '').replace(/…+$/, '').trim()
}

function extractInlineSummary(result: unknown, label: string): string | null {
  if (typeof result !== 'string') return null
  const trimmed = result.trim()
  if (
    !trimmed ||
    trimmed === '执行完成' ||
    trimmed === '已完成' ||
    trimmed === cleanLabel(label) ||
    trimmed.startsWith('{') ||
    trimmed.startsWith('[')
  ) {
    return null
  }
  return trimmed
}

function formatStructuredPayload(tool: ActivityToolItem): string {
  const val =
    typeof tool.result === 'object' && tool.result !== null
      ? tool.result
      : typeof tool.args === 'object' && tool.args !== null
        ? tool.args
        : null
  if (!val) return ''
  if (
    typeof val === 'object' &&
    !Array.isArray(val) &&
    Object.keys(val as Record<string, unknown>).length <= 2 &&
    'step' in (val as Record<string, unknown>) &&
    'query' in (val as Record<string, unknown>)
  ) {
    return ''
  }
  try {
    return JSON.stringify(val, null, 2)
  } catch {
    return ''
  }
}

/**
 * 对应 `ActivityLabel` 核心状态机：
 * - `spawning`：`Background task` 走专属 `oe()`，普通工具走虚线圆 `fe()`
 * - `running`：`Background task` 走专属 `ye()`，普通工具走旋转圆弧 `me()` + 文字 `.text-shimmer`
 * - `completed`：实心勾 `xe()` + 颜色自动转为当前工具的 `--kind` 主色
 * - `failed`：实心红叉 `ve()` + `ActivityDescription` 单目标 `retry_target` 重试入口
 * - 入场动画：克制实体感 `scale: 0.88 -> 1`
 */
export function ActivityLabel({
  tool,
  onRetryTarget,
  onApprove,
  onAlwaysApprove,
  onReject,
  onNeverApprove,
}: {
  tool: ActivityToolItem
  onRetryTarget?: (toolId: string, target?: string, runId?: string) => void
  onApprove?: (toolId: string) => void
  onAlwaysApprove?: (tool: ActivityToolItem) => void
  onReject?: (toolId: string) => void
  onNeverApprove?: (tool: ActivityToolItem) => void
}) {
  const [showCode, setShowCode] = useState(false)
  const [copied, setCopied] = useState(false)

  const effectiveKind =
    tool.id === 'step3' || tool.name === 'candidate_extractor'
      ? 'candidates'
      : tool.id === 'step4' || tool.name === 'evidence_verifier'
        ? 'evidence'
        : tool.kind
  const hue =
    effectiveKind !== tool.kind
      ? resolveHue(effectiveKind)
      : (tool.hue || resolveHue(effectiveKind))
  const isBackgroundTask = tool.name === 'Background task'
  const isBlocked =
    tool.approval === 'never' || tool.approvalStatus === 'blocked'
  const isWaitingAsk = Boolean(
    !isBlocked &&
      (tool.approval === 'ask' || tool.requiresApproval) &&
      tool.approvalStatus === 'pending',
  )

  const inlineSummary = extractInlineSummary(tool.result, tool.label)
  const structuredJson = formatStructuredPayload(tool)
  const effectiveRunId = tool.run_id || tool.runId

  const renderStatusIcon = () => (
    <KindStatusTile
      kind={effectiveKind}
      name={tool.name}
      id={tool.id}
      status={tool.status}
      isBlocked={isBlocked}
      isWaitingAsk={isWaitingAsk}
    />
  )

  const statusTagText = isBlocked
    ? '已拦截'
    : isWaitingAsk
      ? '待确认'
      : tool.status === 'spawning'
        ? isBackgroundTask
          ? '后台排队'
          : '准备中'
        : tool.status === 'running'
          ? isBackgroundTask
            ? '后台运行'
            : null
          : null

  const handleCopy = (e: React.MouseEvent) => {
    e.stopPropagation()
    if (!structuredJson) return
    navigator.clipboard?.writeText(structuredJson).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1400)
    })
  }

  return (
    <motion.div
      initial={{ scale: 0.88, opacity: 0 }}
      animate={{ scale: 1, opacity: isBlocked ? 0.56 : 1 }}
      transition={{ duration: 0.18, ease: [0.16, 1, 0.3, 1] }}
      style={{ ...kindVars(hue), transformOrigin: 'left center' }}
      className="py-0.5"
    >
      {/* 主活动行：状态图标 + 动词描述 + 目标徽章 + 联网/详情辅助标 */}
      <div className="group/act flex items-center gap-2 text-[12.5px] leading-snug min-w-0">
        {renderStatusIcon()}

        <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 min-w-0 flex-1">
          <span
            className={
              isBlocked
                ? 'line-through text-text-faint'
                : tool.status === 'failed'
                  ? 'font-[500] text-fail'
                  : tool.status === 'running' && !isWaitingAsk
                    ? 'font-[500] text-shimmer'
                    : tool.status === 'spawning'
                      ? 'text-text-faint'
                      : 'text-text'
            }
          >
            {cleanLabel(tool.label)}
          </span>

          {statusTagText && (
            <span
              className={`rounded-[4px] px-1.5 py-0 text-[10.5px] leading-[17px] ${
                isBlocked
                  ? 'bg-surface-sunk text-text-faint font-mono'
                  : kindBadge
              }`}
            >
              {isBlocked ? 'Blocked' : statusTagText}
            </span>
          )}

          {tool.target && !tool.id.startsWith('step') && tool.status !== 'spawning' && (
            <span className={`inline-flex items-center gap-1 rounded-[4px] px-1.5 py-0 font-mono text-[10.5px] leading-[18px] ${kindBadge}`}>
              <KindFilledIcon kind={tool.kind} name={tool.name} className="size-2.5 shrink-0" />
              <span className="truncate max-w-[200px]">{tool.target}</span>
            </span>
          )}

          {(tool.status === 'completed' ||
            tool.status === 'running' ||
            (tool.status === 'spawning' && Array.isArray(tool.tasks) && tool.tasks.length > 0)) &&
            inlineSummary && (
              <ActivityDescription
                toolId={tool.id}
                target={tool.target || tool.name}
                runId={effectiveRunId}
                resultStatus={
                  tool.status === 'completed'
                    ? tool.resultStatus || 'succeeded'
                    : 'responding'
                }
                description={inlineSummary}
              />
            )}
        </div>

        {structuredJson && !isWaitingAsk && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation()
              setShowCode((prev) => !prev)
            }}
            className="opacity-0 group-hover/act:opacity-100 focus:opacity-100 shrink-0 inline-flex items-center gap-1 rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11px] text-text-faint hover:text-text cursor-pointer transition-opacity"
          >
            <Code2 className="size-3" />
            <span>{showCode ? '收起' : '参数'}</span>
          </button>
        )}
      </div>

      {/* 失败 / 超时 / 取消状态描述与单目标 `retry_target` 重跑入口 */}
      {(tool.status === 'failed' ||
        tool.resultStatus === 'timed_out' ||
        tool.resultStatus === 'cancelled') && (
        <ActivityDescription
          toolId={tool.id}
          target={tool.target || tool.name}
          runId={effectiveRunId}
          resultStatus={tool.resultStatus || 'failed'}
          error={tool.error}
          onRetryTarget={onRetryTarget}
        />
      )}

      {/* 实时子条目流 / 任务清单渲染 (`TasksList`) */}
      {Array.isArray(tool.tasks) && tool.tasks.length > 0 && (
        <TasksList
          items={tool.tasks}
          isRunning={tool.status === 'running' || tool.status === 'spawning'}
        />
      )}

      {/* 媒体画廊 (`CardMediaGallery`) */}
      <CardMediaGallery media={tool.media} />

      {/* HITL 三档人工确认打断条 (`ask` 模式：Approve / Always / Deny / Never) */}
      {isWaitingAsk && (
        <div className="starting-enter ml-6 mt-1.5 flex flex-wrap items-center justify-between gap-2 rounded-[8px] bg-surface-sunk/85 px-3 py-2">
          <div className="min-w-0 flex-1 space-y-0.5">
            <div className="flex items-center gap-1.5 flex-wrap">
              <span className={`rounded-[4px] px-1.5 py-0 text-[10.5px] leading-[18px] font-mono ${kindBadge}`}>
                {tool.hitlCategory
                  ? HITL_CATEGORY_LABELS[tool.hitlCategory]
                  : 'HITL 审批确认'}
              </span>
              <span className="font-mono text-[11px] text-text-muted">
                {tool.name}
              </span>
            </div>
            <div className="text-[11.5px] text-text-muted leading-relaxed">
              {tool.riskReason || '该操作涉及受控副作用或外部资源改动，确认后继续执行。'}
            </div>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {onNeverApprove && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation()
                  onNeverApprove(tool)
                }}
                title="设为永不允许 (never)"
                className="rounded-[6px] bg-transparent hover:bg-surface-card border-none px-2 py-1 text-[11px] text-text-faint hover:text-fail cursor-pointer"
              >
                永不允许
              </button>
            )}
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                onReject?.(tool.id)
              }}
              className="btn-reject rounded-[6px] px-2.5 py-1 text-[11.5px] font-[480] cursor-pointer"
            >
              拒绝
            </button>
            {onAlwaysApprove && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation()
                  onAlwaysApprove(tool)
                }}
                title="设为始终自动放行 (always)"
                className="btn-reject rounded-[6px] px-2.5 py-1 text-[11.5px] font-[480] cursor-pointer"
              >
                始终允许
              </button>
            )}
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                onApprove?.(tool.id)
              }}
              className={`${kindSolid} rounded-[6px] border-none px-2.5 py-1 text-[11.5px] font-[500] cursor-pointer hover:opacity-92 transition-opacity`}
            >
              允许执行
            </button>
          </div>
        </div>
      )}

      {/* 按需展开的参数 / 结果代码块 */}
      {(showCode || (isWaitingAsk && structuredJson)) && structuredJson && (
        <div className="starting-enter ml-6 mt-1.5 group/code relative rounded-[7px] bg-surface-sunk px-2.5 py-1.5">
          <button
            type="button"
            onClick={handleCopy}
            className="opacity-0 group-hover/code:opacity-100 transition-opacity absolute top-1 right-1.5 inline-flex items-center gap-1 rounded-[5px] border border-line bg-surface-card px-1.5 py-0.5 text-[10px] text-text-muted hover:text-text cursor-pointer"
          >
            <Copy className="size-2.5" />
            {copied ? '已复制' : '复制'}
          </button>
          <pre className="m-0 max-h-[140px] overflow-auto font-mono text-[11px] leading-[1.55] text-text-muted whitespace-pre">
            {structuredJson}
          </pre>
        </div>
      )}
    </motion.div>
  )
}
