import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiPut } from '../../../api/client'
import { storage } from '../../../shared/utils/storage'

export type ApprovalPreference = 'always' | 'ask' | 'never'

export type HitlCategory =
  | 'hitl-secrets'
  | 'hitl-project-edit'
  | 'hitl-questions'
  | 'hitl-resize-compute'
  | 'hitl-mcp'
  | 'hitl-media'

export interface ToolApprovalPreference {
  integration_name: string
  tool_name: string
  approval_preference: ApprovalPreference
  config?: Record<string, unknown>
}

export const HITL_CATEGORY_LABELS: Record<HitlCategory, string> = {
  'hitl-secrets': '密钥与凭据授权',
  'hitl-project-edit': '工作区文件写入',
  'hitl-questions': '意图澄清确认',
  'hitl-resize-compute': '深度算力配额',
  'hitl-mcp': '跨平台 MCP 调用',
  'hitl-media': '媒体生成与导出',
}

const LOCAL_PREF_KEY = 'food_agent_tool_approval_prefs_v1'

/**
 * 对应 `app-shared` 中的规范化转换器 `YCe`：默认策略为 `'ask'`
 */
export const normalizeToolApproval = (
  raw: Partial<ToolApprovalPreference>,
): ToolApprovalPreference => ({
  integration_name: raw.integration_name ?? '',
  tool_name: raw.tool_name ?? '',
  approval_preference:
    raw.approval_preference === 'always' ||
    raw.approval_preference === 'ask' ||
    raw.approval_preference === 'never'
      ? raw.approval_preference
      : 'ask',
  config: raw.config,
})

export function getCachedToolApprovalPrefs(): ToolApprovalPreference[] {
  const raw = storage.get<Partial<ToolApprovalPreference>[]>(LOCAL_PREF_KEY, [])
  return Array.isArray(raw) ? raw.map(normalizeToolApproval) : []
}

export function resolveToolApprovalPolicy(
  prefs: ToolApprovalPreference[],
  toolName: string,
  explicitFallback?: ApprovalPreference,
): ApprovalPreference {
  const matched = prefs.find((p) => p.tool_name === toolName)
  if (matched) return matched.approval_preference
  return explicitFallback ?? 'always'
}

/**
 * 同步 `GET / PUT /v1/user/preferences/tool-approval` 三档偏好（`always` / `ask` / `never`）
 */
export function useToolApprovalPreferences() {
  const qc = useQueryClient()

  const query = useQuery<ToolApprovalPreference[]>({
    queryKey: ['user-tool-approval-prefs'],
    staleTime: 60_000,
    queryFn: async () => {
      try {
        const res: any = await apiGet('/v1/user/preferences/tool-approval')
        const list = Array.isArray(res?.data)
          ? res.data.map(normalizeToolApproval)
          : getCachedToolApprovalPrefs()
        storage.set(LOCAL_PREF_KEY, list)
        return list
      } catch {
        return getCachedToolApprovalPrefs()
      }
    },
  })

  const updatePref = useMutation({
    mutationFn: async (item: ToolApprovalPreference) => {
      const normalized = normalizeToolApproval(item)
      // 乐观更新本地缓存，确保离线/网络抖动下立即可生效
      const current = qc.getQueryData<ToolApprovalPreference[]>(['user-tool-approval-prefs']) ?? getCachedToolApprovalPrefs()
      const next = current.some((p) => p.tool_name === normalized.tool_name)
        ? current.map((p) => (p.tool_name === normalized.tool_name ? normalized : p))
        : [...current, normalized]
      storage.set(LOCAL_PREF_KEY, next)
      qc.setQueryData(['user-tool-approval-prefs'], next)

      try {
        const res: any = await apiPut('/v1/user/preferences/tool-approval', normalized)
        if (Array.isArray(res?.data)) {
          const synced = res.data.map(normalizeToolApproval)
          storage.set(LOCAL_PREF_KEY, synced)
          return synced
        }
      } catch {
        // 保持本地持久化结果
      }
      return next
    },
    onSuccess: (synced) => {
      qc.setQueryData(['user-tool-approval-prefs'], synced)
    },
  })

  return {
    preferences: query.data ?? getCachedToolApprovalPrefs(),
    setPreference: updatePref.mutate,
  }
}
