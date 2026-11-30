import {
  getDefaultHeaders,
  getDeviceId,
  getTenantId,
  resolveApiUrl,
} from '../shared/api/config'

const getHeaders = (): HeadersInit => getDefaultHeaders()

export async function apiGet<T>(path: string): Promise<T> {
  const res = await fetch(resolveApiUrl(path), { headers: getHeaders() })
  if (!res.ok) throw new Error(`API error: ${res.status}`)
  return res.json()
}

export async function apiPost<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(resolveApiUrl(path), {
    method: 'POST',
    headers: getHeaders(),
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`API error: ${res.status}`)
  return res.json()
}

export async function apiDelete<T>(path: string): Promise<T> {
  const res = await fetch(resolveApiUrl(path), { method: 'DELETE', headers: getHeaders() })
  if (!res.ok) throw new Error(`API error: ${res.status}`)
  return res.json()
}

export async function apiPut<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(resolveApiUrl(path), {
    method: 'PUT',
    headers: getHeaders(),
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`API error: ${res.status}`)
  return res.json()
}

export { getDeviceId, getTenantId }
