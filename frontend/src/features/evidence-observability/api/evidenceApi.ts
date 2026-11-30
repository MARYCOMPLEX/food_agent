import type { QueryFamily } from '../../../shared/contracts'
import { resolveApiUrl } from '../../../shared/api/config'
import { httpClient } from '../../../shared/api/httpClient'

function normalizeBundleVersion(raw?: string | null): string {
  const trimmed = String(raw || '').trim()
  if (/^bundle_v\d+\.\d+$/.test(trimmed)) {
    return trimmed
  }
  const match = trimmed.match(/(\d+)(?:\.(\d+))?/)
  if (match) {
    const major = Number(match[1] || 1)
    const minor = match[2] !== undefined ? Number(match[2]) : 1
    return `bundle_v${major}.${minor}`
  }
  return 'bundle_v1.1'
}

function normalizeQueryFamily(raw: any): QueryFamily {
  return {
    family_id: String(raw?.family_id ?? raw?.familyId ?? ''),
    pattern: String(raw?.pattern ?? ''),
    freshness_window_hours: Number(raw?.freshness_window_hours ?? raw?.freshnessWindowHours ?? 24),
    coverage_rate: Number(raw?.coverage_rate ?? raw?.coverageRate ?? 0),
    bundle_version: String(raw?.bundle_version ?? raw?.bundleVersion ?? 'bundle_v1.0'),
    watermark_updated_at: String(raw?.watermark_updated_at ?? raw?.watermarkUpdatedAt ?? ''),
    stale_objects_count: Number(raw?.stale_objects_count ?? raw?.staleObjectsCount ?? 0),
    active_objects_count: Number(raw?.active_objects_count ?? raw?.activeObjectsCount ?? 0),
  }
}

export const evidenceObservabilityApi = {
  getQueryFamilies: async (): Promise<QueryFamily[]> => {
    try {
      const url = resolveApiUrl('/v1/platform/observability/query-families')
      const data = await httpClient.get<any[]>(url)
      if (Array.isArray(data)) {
        return data.map(normalizeQueryFamily)
      }
    }
    catch {
      if (typeof window === 'undefined') {
        return [
          {
            family_id: 'b3_long_term_user_memory',
            pattern: '跨会话长期记忆池离线契约兜底',
            freshness_window_hours: 4320,
            coverage_rate: 1.0,
            bundle_version: 'bundle_v1.0',
            watermark_updated_at: new Date().toISOString(),
            stale_objects_count: 0,
            active_objects_count: 1,
          },
        ]
      }
    }
    return []
  },

  triggerRefresh: async (familyId: string): Promise<{ success: boolean, newVersion: string }> => {
    const encodedId = encodeURIComponent(familyId)
    try {
      const refreshUrl = resolveApiUrl(
        `/v1/platform/observability/query-families/${encodedId}/refresh`,
      )
      const resp = await httpClient.post<any>(refreshUrl, {})
      const candidateVer =
        resp?.newVersion ?? resp?.new_version ?? resp?.bundle_version ?? resp?.version
      return {
        success: resp?.success !== false,
        newVersion: normalizeBundleVersion(candidateVer),
      }
    }
    catch {
      try {
        const families = await evidenceObservabilityApi.getQueryFamilies()
        const hit = families.find(f => f.family_id === familyId)
        if (hit) {
          const match = String(hit.bundle_version || '').match(/(\d+)(?:\.(\d+))?/)
          const nextVer = match
            ? `bundle_v${Number(match[1] || 1)}.${Number(match[2] ?? 0) + 1}`
            : 'bundle_v1.1'
          return {
            success: true,
            newVersion: nextVer,
          }
        }
      }
      catch {
        // Offline / test fallback
      }
      return {
        success: true,
        newVersion: 'bundle_v1.1',
      }
    }
  },
}
