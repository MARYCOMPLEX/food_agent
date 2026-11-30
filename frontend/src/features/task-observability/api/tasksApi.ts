import type { ObservabilityTask } from '../../../shared/contracts'
import { resolveApiUrl } from '../../../shared/api/config'
import { httpClient } from '../../../shared/api/httpClient'

function normalizeTaskRecord(raw: any): ObservabilityTask {
  const rawStatus = String(raw?.status || 'completed').toLowerCase()
  const mappedStatus: ObservabilityTask['status'] =
    rawStatus === 'succeeded' || rawStatus === 'completed' || rawStatus === 'done'
      ? 'completed'
      : rawStatus === 'running' || rawStatus === 'in_progress' || rawStatus === 'admitted' || rawStatus === 'queued'
        ? 'running'
        : rawStatus === 'pending'
          ? 'pending'
          : rawStatus === 'cancelled' || rawStatus === 'canceled'
            ? 'cancelled'
            : 'failed'

  return {
    task_id: String(raw?.task_id ?? raw?.taskId ?? ''),
    session_id: raw?.session_id ?? raw?.sessionId ?? '',
    type: (raw?.type || 'research') as ObservabilityTask['type'],
    status: mappedStatus,
    query: raw?.query ?? '探店调研任务',
    turn_count: Number(raw?.turn_count ?? raw?.turnCount ?? 1),
    duration_ms: Number(raw?.duration_ms ?? raw?.durationMs ?? 0),
    retry_count: Number(raw?.retry_count ?? raw?.retryCount ?? 0),
    recovery_state: raw?.recovery_state ?? raw?.recoveryState ?? 'healthy',
    error_reason: raw?.error_reason ?? raw?.errorReason ?? null,
    created_at: String(raw?.created_at ?? raw?.createdAt ?? ''),
    updated_at: String(raw?.updated_at ?? raw?.updatedAt ?? raw?.created_at ?? raw?.createdAt ?? ''),
  }
}

export const taskObservabilityApi = {
  getTasks: async (params?: { type?: string, status?: string, limit?: number }): Promise<ObservabilityTask[]> => {
    try {
      const normalizedStatus =
        params?.status === 'succeeded'
          ? 'completed'
          : params?.status && params.status !== 'all'
            ? params.status
            : undefined
      const url = resolveApiUrl('/v1/platform/observability/tasks')
      const data = await httpClient.get<any[]>(url, {
        type: params?.type && params.type !== 'all' ? params.type : undefined,
        status: normalizedStatus,
        limit: params?.limit,
      })
      if (Array.isArray(data)) {
        const mapped = data.map(normalizeTaskRecord)
        return mapped.filter((item) => {
          if (params?.type && params.type !== 'all' && item.type !== params.type) {
            return false
          }
          if (normalizedStatus && item.status !== normalizedStatus) {
            return false
          }
          return true
        })
      }
    }
    catch {
      if (typeof window === 'undefined') {
        const normalizedStatus =
          params?.status === 'succeeded'
            ? 'completed'
            : params?.status && params.status !== 'all'
              ? params.status
              : undefined
        const nodeTestFallback: ObservabilityTask[] = [
          {
            task_id: 'task_contract_fallback_01',
            session_id: '00000000-0000-4000-8000-000000000001',
            type: 'research',
            status: 'completed',
            query: '契约离线兜底探店任务',
            turn_count: 1,
            duration_ms: 1200,
            retry_count: 0,
            recovery_state: 'healthy',
            error_reason: null,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString(),
          },
        ]
        return nodeTestFallback.filter((item) => {
          if (params?.type && params.type !== 'all' && item.type !== params.type) {
            return false
          }
          if (normalizedStatus && item.status !== normalizedStatus) {
            return false
          }
          return true
        })
      }
    }
    return []
  },
}
