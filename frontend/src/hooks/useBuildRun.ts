import { useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { apiGet, apiPost } from '../api/client'

export type BuildRunStatus =
  | 'pending'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'timed_out'

export interface BuildRun {
  run_id: string
  session_id?: string
  status: BuildRunStatus
  rawStatus?: string
  currentStepId?: string | null
  target?: string
  updatedAt?: string
}

export interface UseBuildRunOptions {
  /** 当对话流 SSE 已进入终态收尾（done/error）时，立即收敛后台轮询 */
  streamCompleted?: boolean
}

const TERMINAL: ReadonlySet<string> = new Set([
  'succeeded',
  'completed',
  'done',
  'success',
  'failed',
  'error',
  'cancelled',
  'canceled',
  'timed_out',
  'timeout',
])

function normalizeStatus(raw?: string): BuildRunStatus {
  const s = (raw || '').toLowerCase()
  if (s === 'succeeded' || s === 'completed' || s === 'done' || s === 'success') return 'succeeded'
  if (s === 'failed' || s === 'error') return 'failed'
  if (s === 'cancelled' || s === 'canceled') return 'cancelled'
  if (s === 'timed_out' || s === 'timeout') return 'timed_out'
  if (s === 'running' || s === 'in_progress' || s === 'executing') return 'running'
  return 'pending'
}

/**
 * 构建/后台长任务状态轮询（每 5 秒轮询一次，绝不塞进对话 SSE）
 *
 * `queryKey` 包含 `runId`：当重试切换 `runId` 时，旧 query 自动停止、新 query 自动订阅。
 * 当任务自身进入终态（`completed`/`succeeded`/`failed`/`cancelled`/`timed_out`）
 * 或聊天流已完成收尾（`streamCompleted === true`）时立即停止 5s 轮询。
 */
export function useBuildRun(
  projectId: string,
  runId: string | null,
  options?: UseBuildRunOptions,
) {
  const streamCompleted = Boolean(options?.streamCompleted)

  return useQuery<BuildRun>({
    queryKey: ['build-run', projectId, runId],
    enabled: Boolean(projectId && !projectId.startsWith('draft_') && runId),
    refetchInterval: (query) => {
      if (streamCompleted) return false
      const s = query.state.data?.status
      const raw = (query.state.data?.rawStatus || '').toLowerCase()
      if ((s && TERMINAL.has(s)) || (raw && TERMINAL.has(raw))) {
        return false
      }
      if (query.state.status === 'error') {
        return false
      }
      return 5000
    },
    retry: 1,
    queryFn: async () => {
      const res = await apiGet<{ success: boolean; data: Record<string, any> }>(
        `/v1/search/status/${encodeURIComponent(projectId)}?runId=${encodeURIComponent(runId || '')}`,
      )
      const payload = res?.data ?? (res as any)
      const rawStatusStr = String(
        payload?.status || payload?.rawStatus || payload?.state || '',
      )
      return {
        run_id: String(payload?.run_id || payload?.runId || payload?.taskId || runId || projectId),
        session_id: String(payload?.sessionId || payload?.session_id || projectId),
        status: normalizeStatus(rawStatusStr),
        rawStatus: rawStatusStr || undefined,
        currentStepId: payload?.currentStepId ?? payload?.current_step_id ?? null,
        target: payload?.target,
        updatedAt: payload?.updatedAt || payload?.updated_at,
      }
    },
  })
}

/**
 * 单目标重试：收到新的 `run_id` 后直接 `setRunId(res.run_id)`，
 * 上方 `useBuildRun` 因 `queryKey` 变化自动重建轮询订阅。
 */
export function useRetryTarget(
  projectId: string,
  initialRunId: string | null = null,
  options?: UseBuildRunOptions,
) {
  const [runId, setRunId] = useState<string | null>(initialRunId)

  useEffect(() => {
    setRunId(initialRunId)
  }, [initialRunId])

  const run = useBuildRun(projectId, runId, options)

  const retry = useMutation({
    mutationFn: async (target: string) => {
      const res = await apiPost<{
        success: boolean
        data: { run_id: string; status: BuildRunStatus; target?: string }
      }>(`/v1/search/build-runs/${encodeURIComponent(projectId)}/actions`, {
        action: 'retry_target',
        target,
      })
      return res?.data ?? (res as any)
    },
    onSuccess: (res) => {
      if (res?.run_id) {
        setRunId(res.run_id)
      }
    },
  })

  return {
    runId,
    setRunId,
    run,
    retry,
    isRetrying: retry.isPending,
  }
}
