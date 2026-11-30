export const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL ?? (import.meta.env.DEV ? '' : 'http://localhost:8000')

const UUID_V4_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i

const memoryStorage: Record<string, string> = {}

function safeGetItem(key: string): string | null {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      return window.localStorage.getItem(key)
    }
  }
  catch {}
  return memoryStorage[key] || null
}

function safeSetItem(key: string, value: string): void {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.setItem(key, value)
      return
    }
  }
  catch {}
  memoryStorage[key] = value
}

export function isValidUuid(value?: string | null): boolean {
  return Boolean(value && UUID_V4_RE.test(value.trim()))
}

export function generateUuidV4(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (ch) => {
    const r = (Math.random() * 16) | 0
    const v = ch === 'x' ? r : (r & 0x3) | 0x8
    return v.toString(16)
  })
}

export function getDeviceId(): string {
  const storedPrimary = safeGetItem('food_agent_device_id')
  const storedLegacy = safeGetItem('deviceId')

  let deviceId =
    (isValidUuid(storedPrimary) ? storedPrimary : null) ||
    (isValidUuid(storedLegacy) ? storedLegacy : null) ||
    storedPrimary ||
    storedLegacy

  if (!deviceId) {
    deviceId = generateUuidV4()
  }

  safeSetItem('food_agent_device_id', deviceId)
  safeSetItem('deviceId', deviceId)
  return deviceId
}

export function getTenantId(): string {
  const storedUserId = safeGetItem('food_agent_user_id')
  const storedTenantId = safeGetItem('food_agent_tenant_id')

  let tenantId =
    (isValidUuid(storedUserId) ? storedUserId : null) ||
    (isValidUuid(storedTenantId) ? storedTenantId : null) ||
    storedTenantId ||
    storedUserId

  if (!tenantId) {
    tenantId = generateUuidV4()
  }

  safeSetItem('food_agent_tenant_id', tenantId)
  safeSetItem('food_agent_user_id', tenantId)
  return tenantId
}

/**
 * 若后端 `/v1/user/profile` 已为旧版非 UUID 身份解析出权威 `users.id` UUID，
 * 平滑记录原旧值并同步权威 UUID，确保后续收藏、历史、统计与记忆读写完全对齐。
 */
export function syncResolvedUserId(resolvedUuid?: string | null): void {
  if (!isValidUuid(resolvedUuid)) return
  const cleanUuid = resolvedUuid!.trim()
  const current = safeGetItem('food_agent_tenant_id')
  if (current && current !== cleanUuid && !isValidUuid(current)) {
    safeSetItem('food_agent_legacy_tenant_id', current)
  }
  safeSetItem('food_agent_user_id', cleanUuid)
  if (!current || !isValidUuid(current)) {
    safeSetItem('food_agent_tenant_id', cleanUuid)
  }
}

export function resolveApiUrl(endpoint: string): string {
  if (endpoint.startsWith('http://') || endpoint.startsWith('https://')) {
    return endpoint
  }
  const normalizedPath = endpoint.startsWith('/') ? endpoint : `/${endpoint}`
  if (API_BASE_URL) {
    return `${API_BASE_URL}${normalizedPath}`
  }
  if (typeof window === 'undefined') {
    const nodeBase =
      (typeof process !== 'undefined' && process.env?.VITE_API_BASE_URL) ||
      'http://127.0.0.1:8000'
    return `${nodeBase}${normalizedPath}`
  }
  return normalizedPath
}

export function getDefaultHeaders(): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    'X-User-Id': getTenantId(),
    'X-Device-Id': getDeviceId(),
  }
}
