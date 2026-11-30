import { httpClient } from '../../../shared/api/httpClient'
import type {
  PlatformLoginFlow,
  PlatformQrPresentation,
} from '../../../shared/contracts'

const inFlightQrStarts = new Map<string, { promise: Promise<PlatformLoginFlow>; expiresAt: number }>()

export const platformLoginApi = {
  startQrLogin: async (
    platform: string,
    accountRef: string,
    options?: { forceNew?: boolean },
  ): Promise<PlatformLoginFlow> => {
    const cacheKey = `${platform}:${accountRef}`
    const now = Date.now()
    if (!options?.forceNew) {
      const existing = inFlightQrStarts.get(cacheKey)
      if (existing && existing.expiresAt > now) {
        return existing.promise
      }
    }
    const promise = httpClient
      .post<any>(`/v1/platform/accounts/${platform}/${accountRef}/login/qr`, { mode: 'qr' })
      .then((res) => (res?.flow || res) as PlatformLoginFlow)
      .catch((err) => {
        inFlightQrStarts.delete(cacheKey)
        throw err
      })
    inFlightQrStarts.set(cacheKey, { promise, expiresAt: now + 1500 })
    return promise
  },

  startBrowserAssistedLogin: async (platform: string, accountRef: string): Promise<PlatformLoginFlow> => {
    const res = await httpClient.post<any>(
      `/v1/platform/accounts/${platform}/${accountRef}/login/browser`,
      {},
    )
    return (res?.flow || res) as PlatformLoginFlow
  },

  importCookieSession: async (platform: string, accountRef: string, cookie: string): Promise<any> => {
    return httpClient.post<any>(
      `/v1/platform/accounts/${platform}/${accountRef}/login/cookie`,
      { cookie },
    )
  },

  getQrPresentation: async (flowId: string): Promise<PlatformQrPresentation> => {
    return httpClient.get<PlatformQrPresentation>(`/v1/platform/login/${flowId}/qr`)
  },

  pollLoginStatus: async (flowId: string): Promise<PlatformLoginFlow> => {
    const res = await httpClient.post<any>(`/v1/platform/login/${flowId}/poll`)
    return (res?.flow || res) as PlatformLoginFlow
  },

  cancelLogin: async (flowId: string, reason?: string): Promise<{ success: boolean }> => {
    return httpClient.post<{ success: boolean }>(`/v1/platform/login/${flowId}/cancel`, {
      reason: reason || 'user_cancelled',
    })
  },

  getLoginStatus: async (flowId: string): Promise<PlatformLoginFlow> => {
    return httpClient.get<PlatformLoginFlow>(`/v1/platform/login/${flowId}/status`)
  },
}
