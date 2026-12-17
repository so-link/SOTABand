/** Hub 资源编号仅在当前站点内有效；发布者名称用于展示，不参与身份匹配。 */
export interface MarketRelease {
  id: string
  version: string
  notes: string
  dependencies: string
  minAppVersion: string | null
  fileName: string
  size: number
  sha256: string
  compatibilityHint?: string
}

export interface MarketTool {
  id: string
  title: string
  summary: string
  description: string
  license: string
  author: { name: string }
  tags: string[]
  releases: MarketRelease[]
}

export interface MarketCatalog {
  items: MarketTool[]
  page: number
  pages: number
  total: number
  site: string
}

async function read<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch('/api/market/' + path, { signal })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(typeof body.detail === 'string' ? body.detail : '在线工具库请求失败')
  }
  return response.json()
}

export const marketApi = {
  list: (q: string, page: number, signal: AbortSignal) =>
    read<MarketCatalog>('tools?' + new URLSearchParams({ q, page: String(page) }), signal),
  detail: (id: string, signal: AbortSignal) => read<MarketTool>('tools/' + encodeURIComponent(id), signal),
  download: (id: string) => read<{ url: string }>('releases/' + encodeURIComponent(id) + '/download'),
}
