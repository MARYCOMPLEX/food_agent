import { RotateCcw } from 'lucide-react'

export type ResultStatus =
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'timed_out'
  | 'responding'

export interface ActivityDescriptionProps {
  toolId: string
  target?: string
  runId?: string
  resultStatus?: ResultStatus
  description?: string | null
  error?: string
  onRetryTarget?: (toolId: string, target?: string, runId?: string) => void
}

const RESULT_STATUS_TEXT: Record<ResultStatus, string> = {
  succeeded: '已完成',
  failed: '执行失败',
  cancelled: '已取消',
  timed_out: '执行超时',
  responding: '流式响应中…',
}

/**
 * 对应 `ActivityDescription`：承载 `cancelled / failed / succeeded / timed_out / responding`
 * 互补结果态描述，并提供单目标 `retry_target` 重试重订阅入口。
 */
export function ActivityDescription({
  toolId,
  target,
  runId,
  resultStatus,
  description,
  error,
  onRetryTarget,
}: ActivityDescriptionProps) {
  const isErrorLike =
    Boolean(error) ||
    resultStatus === 'failed' ||
    resultStatus === 'timed_out' ||
    resultStatus === 'cancelled'

  const text =
    error ||
    description ||
    (resultStatus && resultStatus !== 'succeeded'
      ? RESULT_STATUS_TEXT[resultStatus]
      : null)

  if (!text && !isErrorLike) return null

  if (isErrorLike) {
    return (
      <div className="starting-enter ml-6 mt-1 flex flex-wrap items-center gap-2 text-[12px]">
        <span className="text-fail leading-snug break-words">
          {resultStatus === 'timed_out' && !error ? '请求超时：' : ''}
          {text || '单步目标执行失败'}
        </span>
        {onRetryTarget && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation()
              onRetryTarget(toolId, target, runId)
            }}
            className="inline-flex items-center gap-1 rounded-[5px] bg-transparent hover:bg-surface-sunk border-none px-1.5 py-0.5 text-[11.5px] font-[500] text-text underline underline-offset-2 cursor-pointer"
          >
            <RotateCcw className="size-3" />
            <span>重试目标</span>
          </button>
        )}
      </div>
    )
  }

  return (
    <span className="text-[12px] text-text-muted truncate">
      · {text}
    </span>
  )
}
