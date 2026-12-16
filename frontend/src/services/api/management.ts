export async function request<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const res = await fetch('/api/' + path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    const { detail } = await res.json().catch(() => ({ detail: null }))
    if (Array.isArray(detail)) throw new Error(detail.map((v) => v.loc.join('.') + ' ' + v.msg).join('\n'))
    throw new Error(detail?.errors?.join('\n') || detail || `请求失败 (${res.status})`)
  }
  return res.json()
}
