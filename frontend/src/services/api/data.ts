const BASE_URL = ''

/** 通用 SSE 解析：逐 event 分发，返回 done 事件的 data。
 *  若流意外结束（网络中断等）但已收到正文，返回已累积的内容而非直接报错。 */
async function _consumeSse(
  res: Response,
  onDelta?: (token: string) => void,
  onReasoning?: (token: string) => void,
  contentKey: string = 'spec_md',
): Promise<Record<string, unknown>> {
  const reader = res.body?.getReader()
  if (!reader) throw new Error('No response body')
  const decoder = new TextDecoder()
  let buffer = '', currentEvent = ''
  let content = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n'); buffer = lines.pop() || ''
    for (const line of lines) {
      if (line.startsWith('event: ')) { currentEvent = line.slice(7).trim() }
      else if (line.startsWith('data: ')) {
        let data: Record<string, unknown>
        try { data = JSON.parse(line.slice(6)) } catch { continue }
        if (currentEvent === 'delta' && onDelta && typeof data.token === 'string') {
          content += data.token
          onDelta(data.token)
        } else if (currentEvent === 'reasoning' && onReasoning && typeof data.token === 'string') {
          onReasoning(data.token)
        } else if (currentEvent === 'error') {
          throw new Error(String(data.detail || '生成失败'))
        } else if (currentEvent === 'done') {
          return data
        }
        currentEvent = ''
      } else if (line === '') { currentEvent = '' }
    }
  }
  // 流意外结束：若已收到正文，返回已累积内容（网络中断时尽量保住成果）
  if (content.trim()) {
    return { [contentKey]: content, _partial: true }
  }
  throw new Error('流意外结束，未收到 done 事件')
}

export const dataApi = {
  async generateSpec(
    description: string,
    files: Array<Record<string, unknown>>,
    onDelta?: (token: string) => void,
    onReasoning?: (token: string) => void,
    signal?: AbortSignal,
  ): Promise<{ spec_md: string; tags: string[] }> {
    const res = await fetch(`${BASE_URL}/api/data/generate-spec`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description, files }),
      signal,
    })
    if (!res.ok) throw new Error((await res.json().catch(() => ({ detail: res.statusText }))).detail)
    const data = await _consumeSse(res, onDelta, onReasoning)
    return data as { spec_md: string; tags: string[] }
  },

  async scanDirectory(path: string) {
    const res = await fetch(`${BASE_URL}/api/data/scan-directory`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    })
    if (!res.ok) throw new Error((await res.json().catch(() => ({ detail: res.statusText }))).detail)
    return res.json() as Promise<Record<string, unknown>>
  },

  async load(datasetId: string) {
    const res = await fetch(`${BASE_URL}/api/data/load?dataset=${encodeURIComponent(datasetId)}`)
    if (!res.ok) throw new Error((await res.json().catch(() => ({ detail: res.statusText }))).detail)
    return res.json() as Promise<Record<string, unknown>>
  },

  /**
   * 列出数据集。
   * @param availableOnly 默认 true：只返回本机真实存在数据的数据集。
   *   注册表常包含他人环境的条目（data_path 指向对方机器），默认过滤掉，
   *   避免展示能选中、但一运行就报“路径不存在”的幽灵数据集。
   */
  async list(availableOnly: boolean = true): Promise<{
    datasets: Array<Record<string, unknown>>
    total: number
    available_count: number
    unavailable_count: number
  }> {
    const url = `${BASE_URL}/api/data/list?available_only=${availableOnly ? 'true' : 'false'}`
    const res = await fetch(url)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  async register(specMd: string, datasetName: string, dataPath: string, fileCount: number, totalSize: number, formats: string[], sourceFileIds: string[]) {
    const res = await fetch(`${BASE_URL}/api/data/register`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        specMd,
        datasetName,
        dataPath,
        fileCount,
        totalSize,
        formats,
        sourceFileIds,
      }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || err.message || '注册失败')
    }
    return res.json() as Promise<{ dataset_id: string; entry: Record<string, unknown> }>
  },

  async delete(datasetId: string) {
    const res = await fetch(`${BASE_URL}/api/data/${encodeURIComponent(datasetId)}`, { method: 'DELETE' })
    if (!res.ok) throw new Error((await res.json().catch(() => ({ detail: res.statusText }))).detail)
    return res.json() as Promise<{ success: boolean }>
  },

  async listFiles(datasetId: string) {
    const res = await fetch(`${BASE_URL}/api/data/${encodeURIComponent(datasetId)}/files`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json() as Promise<{ files: Array<{ name: string; path: string; format: string; size: number }>; count: number }>
  },

  /**
   * 向数据集添加对象（文件/文件夹），返回与 /preview 同形的最新详情。
   * 仅平台托管目录可写；同名对象后端返回 409。
   */
  async addFiles(
    datasetId: string,
    items: Array<{ file: File; relPath?: string }>,
  ): Promise<Record<string, unknown>> {
    const formData = new FormData()
    for (const { file, relPath } of items) {
      formData.append('files', file)
      formData.append('rel_paths', relPath || '')
    }
    const res = await fetch(`${BASE_URL}/api/data/${encodeURIComponent(datasetId)}/files`, {
      method: 'POST', body: formData,
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      const detail = typeof err.detail === 'string' ? err.detail : (err.detail ? JSON.stringify(err.detail) : '添加失败')
      throw new Error(detail)
    }
    return res.json()
  },

  /** 从数据集删除对象（paths 为数据集内相对路径），返回与 /preview 同形的最新详情。 */
  async removeFiles(datasetId: string, paths: string[]): Promise<Record<string, unknown>> {
    const res = await fetch(`${BASE_URL}/api/data/${encodeURIComponent(datasetId)}/files`, {
      method: 'DELETE', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paths }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      const detail = typeof err.detail === 'string' ? err.detail : (err.detail ? JSON.stringify(err.detail) : '删除失败')
      throw new Error(detail)
    }
    return res.json()
  },
}
