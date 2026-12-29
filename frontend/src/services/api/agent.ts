import type { ResourceContract } from '@/types/graph'
import { request } from './management'
import type { AgentGovernanceMeta } from '@/types/resources'
/** Agent CRUD API 服务 */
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

export const agentApi = {
  contract: (spec_md: string) =>
    request<{contract: ResourceContract | null}>('schemes/graph/contract', 'POST', {kind: 'agent', spec_md}),
  async generateSpec(
    description: string,
    role?: string,
    onDelta?: (token: string) => void,
    onReasoning?: (token: string) => void,
    signal?: AbortSignal,
  ): Promise<{ spec_md: string }> {
    const res = await fetch(`${BASE_URL}/api/agent/generate-spec`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description, role }),
      signal,
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    const data = await _consumeSse(res, onDelta, onReasoning)
    return data as { spec_md: string }
  },

  async generateCode(
    specMd: string,
    onDelta?: (token: string) => void,
    onReasoning?: (token: string) => void,
    signal?: AbortSignal,
  ): Promise<{ code: string; sandbox_results: Record<string, unknown> }> {
    const idMatch = specMd.match(/^id:\s*(.+)$/m)
    const nameMatch = specMd.match(/^name:\s*(.+)$/m)
    const roleMatch = specMd.match(/^role:\s*(.+)$/m)
    const res = await fetch(`${BASE_URL}/api/agent/generate-code`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        specMd, agentId: idMatch?.[1]?.trim() || 'custom-agent',
        agentName: nameMatch?.[1]?.trim() || 'Custom Agent',
        role: roleMatch?.[1]?.trim() || 'task',
      }),
      signal,
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    const data = await _consumeSse(res, onDelta, onReasoning, 'code')
    return data as { code: string; sandbox_results: Record<string, unknown> }
  },

  async register(specMd: string, code: string, demandDesc: string = '', governance?: AgentGovernanceMeta): Promise<{ agent_id: string; entry: Record<string, unknown> }> {
    const idMatch = specMd.match(/^id:\s*(.+)$/m)
    const nameMatch = specMd.match(/^name:\s*(.+)$/m)
    const roleMatch = specMd.match(/^role:\s*(.+)$/m)
    const res = await fetch(`${BASE_URL}/api/agent/register`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        specMd, code, agentId: idMatch?.[1]?.trim() || 'custom-agent',
        agentName: nameMatch?.[1]?.trim() || 'Custom Agent',
        role: roleMatch?.[1]?.trim() || 'task', demandDesc, governance,
      }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  async list(): Promise<{ agents: Array<Record<string, unknown>> }> {
    const res = await fetch(`${BASE_URL}/api/agent/list`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  async get(agentId: string): Promise<{
    governance?: AgentGovernanceMeta; spec_md: string; code: string; has_demand: boolean; demand_md: string
  } & Record<string, unknown>> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 保存手工编辑后的 MD 规范文档 */
  async saveSpec(agentId: string, specMd: string, governance?: Partial<AgentGovernanceMeta>): Promise<{ saved: string }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/save-spec`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ spec_md: specMd, governance }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 单独保存 Step1 的需求描述（不动规范文档与代码） */
  async saveStep1(agentId: string, demandMd: string): Promise<{ saved: string; written: string[] }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/save-step1`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ demand_md: demandMd }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** fork 状态（覆盖层）：是否内置、是否已有我的副本、上游是否有更新 */
  async getForkStatus(agentId: string): Promise<{
    is_builtin: boolean
    owner?: string
    is_owner: boolean
    has_copy: boolean
    forked: boolean
    forked_from: { forked_at: string; builtin_hash: string } | null
    upstream_changed: boolean
    base_available?: boolean
  }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/fork-status`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 上游 vs 本地副本的三方差异（fork 基准 → 上游 / 本地） */
  async forkDiff(agentId: string): Promise<{
    base_available: boolean
    files: Array<Record<string, unknown>>
  }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/fork-diff`)
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 把上游选中的文件同步到私有副本；本地改动默认受保护 */
  async forkSync(agentId: string, files: string[], force = false): Promise<{
    synced: string[]
    skipped: Array<Record<string, unknown>>
    conflicts: Array<Record<string, unknown>>
  }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/fork-sync`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ files, force }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 把内置 Agent 复制为我的私有副本（已存在则按当前内置重新复制） */
  async fork(agentId: string): Promise<{ forked: string; files: number }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/fork`, { method: 'POST' })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 丢弃我的副本，恢复为直接使用内置版本 */
  async discardFork(agentId: string): Promise<{ discarded: string }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/fork`, { method: 'DELETE' })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 保存手工微调后的 Agent 代码 */
  async saveCode(agentId: string, code: string): Promise<{ saved: string }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/save-code`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 业务流程图（Agent _step + 规范补充，V6） */
  async businessFlow(agentId: string): Promise<import('@/types/business-flow').BusinessFlowGraph> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/business-flow`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 代码流程图（AST 调用图，保留未展示） */
  async flowchart(agentId: string): Promise<import('@/types/flowchart').FlowchartGraph> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/flowchart`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 代码历史版本列表（V4） */
  async listVersions(agentId: string): Promise<{ versions: Array<Record<string, unknown>> }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/versions`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 读取某个历史版本的代码（含与当前代码的 unified diff） */
  async getVersion(agentId: string, seq: number): Promise<{ seq: number; code: string; diff: string }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/versions/${seq}`)
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 回滚到指定历史版本（写前会先快照当前代码） */
  async rollbackVersion(agentId: string, seq: number): Promise<{ saved: string; rolled_back_to: number }> {
    const res = await fetch(
      `${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/versions/${seq}/rollback`,
      { method: 'POST' },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 保留 / 取消保留某个历史版本：pinned 版本不会被保留策略清理 */
  async pinVersion(agentId: string, seq: number, pinned: boolean): Promise<{ seq: number; pinned: boolean }> {
    const res = await fetch(
      `${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/versions/${seq}/pin`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pinned }),
      },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 按当前上游重建 fork 基准（只写私有根，不覆盖本地文件） */
  async rebuildForkBase(agentId: string): Promise<{ files: number; base_available: boolean }> {
    const res = await fetch(
      `${BASE_URL}/api/agent/${encodeURIComponent(agentId)}/fork-base`,
      { method: 'POST' },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /**
   * 自动调试（SSE 流）：试运行 → LLM 分析 → 改代码 → 再试运行。
   * 事件回调与工具自动调试同构（debug_start/round_start/exec_result/
   * thinking/thinking_stream/analysis_result/llm_error/code_updated/stopped/done）。
   */
  async autoDebug(params: {
    specMd: string
    agentId: string
    agentName: string
    role: string
    code: string
    testInputs: Record<string, unknown>
    onEvent: (type: string, data: Record<string, unknown>) => void
    signal?: AbortSignal
  }): Promise<void> {
    const form = new FormData()
    form.append('spec_md', params.specMd)
    form.append('agent_id', params.agentId)
    form.append('agent_name', params.agentName)
    form.append('role', params.role)
    form.append('code', params.code)
    form.append('test_input_json', JSON.stringify(params.testInputs))

    const res = await fetch(`${BASE_URL}/api/agent/auto-debug`, { method: 'POST', body: form, signal: params.signal })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }

    const reader = res.body?.getReader()
    if (!reader) throw new Error('No response body')

    // 监听 AbortSignal → 立即取消 reader，强制关闭 SSE 连接
    const onAbort = () => reader.cancel()
    params.signal?.addEventListener('abort', onAbort)

    try {
      const decoder = new TextDecoder()
      let buffer = '', currentEvent = ''
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n'); buffer = lines.pop() || ''
        for (const line of lines) {
          if (line.startsWith('event: ')) { currentEvent = line.slice(7).trim() }
          else if (line.startsWith('data: ')) {
            try { params.onEvent(currentEvent || 'message', JSON.parse(line.slice(6))) } catch { /* skip */ }
            currentEvent = ''
          } else if (line === '') { currentEvent = '' }
        }
      }
    } finally {
      params.signal?.removeEventListener('abort', onAbort)
    }
  },

  async stopAutoDebug(agentId: string) {
    const res = await fetch(`${BASE_URL}/api/agent/auto-debug/stop`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ agent_id: agentId }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /**
   * 代码 → 文档反向同步：
   * 使用者手工微调代码后，让 AI 把改动同步回 MD 规范文档。
   */
  async syncSpecFromCode(params: {
    agent_id: string
    code: string
    original_code: string
    current_spec: string
  }): Promise<{ spec_md: string }> {
    const res = await fetch(`${BASE_URL}/api/agent/${encodeURIComponent(params.agent_id)}/sync-spec-from-code`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        agent_id: params.agent_id,
        code: params.code,
        original_code: params.original_code,
        current_spec: params.current_spec,
      }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },
}
