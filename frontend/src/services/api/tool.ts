import type { ResourceContract } from '@/types/graph'
import { request } from './management'
import type { ToolGovernanceMeta } from '@/types/resources'
import type {
  SpecOutline, RefineResult, SpecTable, TableCellUpdateResult,
} from '@/types/spec-outline'
import { authedUrl } from '@/services/api/auth'

/**
 * API 基础 URL — 始终指向 Vite 开发服务器（通过 Vite proxy → 后端 8201）
 */
const BASE_URL = ''

/** 生成前需求澄清的结构化问题 */
export interface ClarifyQuestion {
  id: string
  question: string
  why?: string
  options: string[]
  allowCustom: boolean
  /** 该问题对应的评估维度，供服务端跨轮去重/兜底 */
  dimension?: string
}

/** 生成前需求澄清结果：questions 为空表示需求已足够具体 */
export interface ClarifyResult {
  questions: ClarifyQuestion[]
  coverage: Record<string, unknown>
  enough: boolean
  degraded?: boolean
  round: number
  max_rounds: number
  capped?: boolean
  /** 服务端澄清总时限到期 */
  timed_out?: boolean
  /** 主调用 + JSON 重试均失败，需要用户选择重试或直接生成 */
  clarify_failed?: boolean
}

/** 对话式纠偏的返回结果 */
export interface RefineSpecChatResult {
  updated_md: string
  changed_nodes: string[]
  removed_nodes: string[]
  impact_hint?: string
  note?: string
  changed: boolean
}

/** 通用 SSE 解析的可选差异项：各端点的事件名 / 载荷字段并不统一 */
interface SseOptions {
  /** 增量正文的事件名，默认 'delta' */
  tokenEvent?: string
  /** 增量正文在 data 中的字段名，默认 'token' */
  tokenField?: string
  /** 错误事件的文案字段名，默认 'detail' */
  errorField?: string
  /** 必须收到 done 才算成功：禁用「流中断返回部分正文」兜底，默认 false */
  requireDone?: boolean
}

/** 通用 SSE 解析：逐 event 分发，返回 done 事件的 data。
 *  若流意外结束（网络中断等）但已收到正文，返回已累积的内容而非直接报错。
 *
 *  必须按行解析，不能按 '\n\n' 切帧：sse-starlette 默认用 CRLF 分隔帧
 *  （event: x\r\ndata: y\r\n\r\n），按 '\n\n' 切会一帧都切不出来。 */
async function _consumeSse(
  res: Response,
  onDelta?: (token: string) => void,
  onReasoning?: (token: string) => void,
  contentKey: string = 'spec_md',
  onStatus?: (message: string) => void,
  opts: SseOptions = {},
): Promise<Record<string, unknown>> {
  const {
    tokenEvent = 'delta',
    tokenField = 'token',
    errorField = 'detail',
    requireDone = false,
  } = opts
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
        const tok = data[tokenField]
        if (currentEvent === tokenEvent && onDelta && typeof tok === 'string') {
          content += tok
          onDelta(tok)
        } else if (currentEvent === 'reasoning' && onReasoning && typeof data.token === 'string') {
          onReasoning(data.token)
        } else if (currentEvent === 'status' && onStatus) {
          // 后端非流式收尾阶段（如标签生成）的进度提示
          onStatus(String(data.message || ''))
        } else if (currentEvent === 'error') {
          throw new Error(String(data[errorField] || '生成失败'))
        } else if (currentEvent === 'done') {
          return data
        }
        currentEvent = ''
      } else if (line.trim() === '') { currentEvent = '' }
    }
  }
  // 流意外结束：若已收到正文，返回已累积内容（网络中断时尽量保住成果）
  if (!requireDone && content.trim()) {
    return { [contentKey]: content, _partial: true }
  }
  throw new Error('流意外结束，未收到 done 事件')
}

function extractIdName(md: string) {
  const idMatch = md.match(/^id:\s*(.+)$/m)
  const nameMatch = md.match(/^name:\s*(.+)$/m)
  return { toolId: idMatch?.[1]?.trim() || 'custom-tool', toolName: nameMatch?.[1]?.trim() || 'Custom Tool' }
}

/** 后端澄清载荷（原始 snake_case）。/clarify-spec 的响应与 /clarify-spec-stream
 *  的 done 事件载荷完全一致，因此两边共用同一份映射。 */
interface ClarifyRawResult {
  questions?: Array<{
    id?: string
    question?: string
    why?: string
    options?: string[]
    allow_custom?: boolean
    dimension?: string
  }>
  coverage?: Record<string, unknown>
  enough?: boolean
  degraded?: boolean
  round?: number
  max_rounds?: number
  capped?: boolean
  timed_out?: boolean
  clarify_failed?: boolean
}

/** 把后端载荷映射成前端类型：后端返回 allow_custom，在 API 边界统一转成 allowCustom。 */
function _mapClarifyResult(raw: ClarifyRawResult, round: number): ClarifyResult {
  return {
    questions: (raw.questions || []).map((q, i) => ({
      id: q.id || `q${i + 1}`,
      question: q.question || '',
      why: q.why,
      options: q.options || [],
      allowCustom: q.allow_custom !== false,
      dimension: q.dimension,
    })),
    coverage: raw.coverage || {},
    enough: raw.enough ?? !(raw.questions?.length),
    degraded: raw.degraded,
    round: raw.round ?? round,
    max_rounds: raw.max_rounds ?? 3,
    capped: raw.capped,
    timed_out: raw.timed_out,
    clarify_failed: raw.clarify_failed,
  }
}

export const toolApi = {
  contract: (spec_md: string) =>
    request<{contract: ResourceContract | null}>('schemes/graph/contract', 'POST', {kind: 'tool', spec_md}),
  async generateSpec(
    description: string,
    referenceCode: string = '',
    onDelta?: (token: string) => void,
    onReasoning?: (token: string) => void,
    signal?: AbortSignal,
    onStatus?: (message: string) => void,
  ): Promise<{ spec_md: string; tags: string[] }> {
    const res = await fetch(`${BASE_URL}/api/tool/generate-spec`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description, reference_code: referenceCode }),
      signal,
    })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }
    const data = await _consumeSse(res, onDelta, onReasoning, 'spec_md', onStatus)
    return data as { spec_md: string; tags: string[] }
  },

  /**
   * 生成 MD 前的需求澄清判断（非流式）。
   * 返回空 questions 表示描述已足够具体，可直接生成；失败时由调用方降级。
   *
   * 前端主路径已改用 clarifySpecStream；保留本方法对应后端保留的非 SSE 端点，
   * 作为不依赖流式解析的回退路径。
   */
  async clarifySpec(
    description: string,
    referenceCode: string = '',
    clarifications: Array<{ question: string; answer: string; dimension?: string }> = [],
    round: number = 1,
    signal?: AbortSignal,
  ): Promise<ClarifyResult> {
    const res = await fetch(`${BASE_URL}/api/tool/clarify-spec`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        description,
        reference_code: referenceCode,
        clarifications,
        round,
      }),
      signal,
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail)
    }
    return _mapClarifyResult(await res.json() as ClarifyRawResult, round)
  },

  /**
   * 流式版需求澄清（SSE）：下发模型思考与正文增量，收尾 done 载荷与 clarifySpec 一致。
   * 事件：begin{round} / reasoning{token} / delta{token} / status{message} /
   * done{...} / error{detail}。
   *
   * requireDone：澄清是生成前的闸门，半截流不能当结果用，收不到 done 即视为失败。
   */
  async clarifySpecStream(
    input: {
      description: string
      referenceCode?: string
      clarifications?: Array<{ question: string; answer: string; dimension?: string }>
      round?: number
    },
    onReasoning?: (token: string) => void,
    onDelta?: (token: string) => void,
    onStatus?: (message: string) => void,
    signal?: AbortSignal,
  ): Promise<ClarifyResult> {
    const {
      description, referenceCode = '', clarifications = [], round = 1,
    } = input
    const res = await fetch(`${BASE_URL}/api/tool/clarify-spec-stream`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        description,
        reference_code: referenceCode,
        clarifications,
        round,
      }),
      signal,
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail)
    }
    const data = await _consumeSse(res, onDelta, onReasoning, 'questions', onStatus, {
      tokenEvent: 'delta', tokenField: 'token', errorField: 'detail', requireDone: true,
    })
    return _mapClarifyResult(data as ClarifyRawResult, round)
  },

  /** 读取后端澄清调用的服务端超时（秒） */
  async getClarifyConfig(): Promise<{ timeout_seconds: number }> {
    const res = await fetch(`${BASE_URL}/api/tool/clarify-config`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json() as Promise<{ timeout_seconds: number }>
  },

  /**
   * 按对话修改整篇规范文档（SSE）。
   * 只在 done 事件到达后应用结果，网络中断不会把半截文档写进编辑器。
   */
  async refineSpecChat(
    params: {
      toolId: string
      specMd: string
      messages: Array<{ role: 'user' | 'assistant'; content: string }>
    },
    onDelta?: (token: string) => void,
    signal?: AbortSignal,
  ): Promise<RefineSpecChatResult> {
    const res = await fetch(
      `${BASE_URL}/api/tool/${encodeURIComponent(params.toolId)}/refine-spec-chat`,
      {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ specMd: params.specMd, messages: params.messages }),
        signal,
      },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail)
    }
    const data = await _consumeSse(
      res, onDelta, undefined, 'updated_md', undefined, { requireDone: true })
    return data as unknown as RefineSpecChatResult
  },

  async generateCode(
    specMd: string,
    onDelta?: (token: string) => void,
    onReasoning?: (token: string) => void,
    signal?: AbortSignal,
  ): Promise<{ code: string; params: Array<Record<string, unknown>>; modes?: Array<{ id: string; name: string; desc?: string }> }> {
    const { toolId, toolName } = extractIdName(specMd)
    const res = await fetch(`${BASE_URL}/api/tool/generate-code`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ specMd, toolId, toolName }),
      signal,
    })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }
    const data = await _consumeSse(res, onDelta, onReasoning, 'code')
    return data as { code: string; params: Array<Record<string, unknown>>; modes?: Array<{ id: string; name: string; desc?: string }> }
  },

  async testWithInput(specMd: string, code: string, testInputs: Record<string, unknown>, files?: File[], signal?: AbortSignal, editingToolId?: string | null, entryPort?: string) {
    const { toolId: parsedId, toolName } = extractIdName(specMd)
    const toolId = editingToolId || parsedId
    const form = new FormData()
    if (entryPort) form.append('entry_port', entryPort)
    form.append('spec_md', specMd); form.append('tool_id', toolId); form.append('tool_name', toolName)
    form.append('code', code); form.append('test_input_json', JSON.stringify(testInputs))
    if (files) files.forEach((f) => form.append('files', f))
    const res = await fetch(`${BASE_URL}/api/tool/test`, { method: 'POST', body: form, signal })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }

    const reader = res.body?.getReader()
    if (!reader) throw new Error('No response body')

    const onAbort = () => reader.cancel()
    signal?.addEventListener('abort', onAbort)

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
            try {
              const data = JSON.parse(line.slice(6))
              if (currentEvent === 'result' || currentEvent === 'message') {
                return data as { stdout: string; stderr: string; exit_code: number; success: boolean }
              }
            } catch { /* skip */ }
            currentEvent = ''
          } else if (line === '') { currentEvent = '' }
        }
      }
      throw new Error('No result received')
    } finally {
      signal?.removeEventListener('abort', onAbort)
    }
  },

  async uploadTestFile(file: File) {
    const form = new FormData(); form.append('file', file)
    const res = await fetch(`${BASE_URL}/api/tool/upload-test-file`, { method: 'POST', body: form })
    if (!res.ok) throw new Error('Upload failed')
    return res.json() as Promise<{ file_path: string; file_name: string }>
  },

  async autoDebug(specMd: string, code: string, testInputs: Record<string, string>, files: File[] | undefined, onEvent: (type: string, data: Record<string, unknown>) => void, signal?: AbortSignal, editingToolId?: string | null, governance?: ToolGovernanceMeta) {
    const { toolId: parsedId, toolName } = extractIdName(specMd)
    const toolId = editingToolId || parsedId
    const form = new FormData()
    form.append('spec_md', specMd); form.append('tool_id', toolId); form.append('tool_name', toolName)
    form.append('code', code); form.append('test_input_json', JSON.stringify(testInputs))
    if (governance) form.append('governance_json', JSON.stringify(governance))
    if (files) files.forEach((f) => form.append('files', f))

    const res = await fetch(`${BASE_URL}/api/tool/auto-debug`, { method: 'POST', body: form, signal })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }

    const reader = res.body?.getReader()
    if (!reader) throw new Error('No response body')

    // 监听 AbortSignal → 立即取消 reader，强制关闭 SSE 连接
    const onAbort = () => reader.cancel()
    signal?.addEventListener('abort', onAbort)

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
            try { onEvent(currentEvent || 'message', JSON.parse(line.slice(6))) } catch { /* skip */ }
            currentEvent = ''
          } else if (line === '') { currentEvent = '' }
        }
      }
    } finally {
      signal?.removeEventListener('abort', onAbort)
    }
  },

  async stopAutoDebug(specMd: string, editingToolId?: string | null) {
    const toolId = editingToolId || extractIdName(specMd).toolId
    const res = await fetch(`${BASE_URL}/api/tool/auto-debug/stop`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tool_id: toolId }),
    })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }
    return res.json()
  },

  async register(specMd: string, code: string, testInputs: Record<string, string>, demandDesc: string = '', referenceCode: string = '', tags: string[] = [], governance?: ToolGovernanceMeta) {
    const { toolId, toolName } = extractIdName(specMd)
    const res = await fetch(`${BASE_URL}/api/tool/register`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ specMd, code, toolId, toolName, testData: testInputs, demandDesc, referenceCode, tags, governance }),
    })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }
    return res.json() as Promise<{ tool_id: string; entry: Record<string, unknown> }>
  },

  async list() {
    const res = await fetch(`${BASE_URL}/api/tool/list`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json() as Promise<{ tools: Array<Record<string, unknown>>; debug_max_rounds?: number }>
  },

  /** 导出工具的下载地址（配合 <a download> 使用；多用户模式追加 auth_token） */
  exportUrl(toolId: string) {
    return authedUrl(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/export`)
  },

  /** 导入工具 zip 归档；409 表示同名冲突，调用方确认后带 overwrite 重试 */
  async importTool(file: File, overwrite = false): Promise<{
    ok: boolean; status: number
    body: { imported?: string; overwrote?: boolean; overrode_builtin?: boolean; deps_installed?: boolean; import_warnings?: string[]; detail?: string }
  }> {
    const form = new FormData()
    form.append('file', file)
    if (overwrite) form.append('overwrite', 'true')
    const res = await fetch(`${BASE_URL}/api/tool/import`, { method: 'POST', body: form })
    const body = await res.json().catch(() => ({ detail: res.statusText }))
    return { ok: res.ok, status: res.status, body }
  },

  /** 解析规范文档结构，返回节点树（withSummary=true 时同时生成人话摘要） */
  async getSpecOutline(toolId: string, specMd: string = '', withSummary: boolean = false): Promise<SpecOutline> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/spec-outline`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ spec_md: specMd, with_summary: withSummary }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /**
   * 精化文档中的单个节点。
   * 相比整体重新生成：Token 消耗低、不会改动使用者没提到的段落。
   */
  async refineSpecNode(params: {
    toolId: string
    nodeId: string
    feedback: string
    specMd?: string
    save?: boolean
  }): Promise<RefineResult> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(params.toolId)}/refine-spec-node`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: params.nodeId,
        feedback: params.feedback,
        spec_md: params.specMd || '',
        save: params.save ?? false,
      }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /**
   * 修改表格中的单个单元格（零延迟，不调用 LLM）。
   * 适用于「改参数默认值/类型/必填」这类确定性改动。
   */
  async updateTableCell(params: {
    toolId: string
    nodeId: string
    rowIndex: number
    column: string
    value: string
    specMd?: string
    save?: boolean
  }): Promise<TableCellUpdateResult> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(params.toolId)}/update-table-cell`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: params.nodeId,
        row_index: params.rowIndex,
        column: params.column,
        value: params.value,
        spec_md: params.specMd || '',
        save: params.save ?? false,
      }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 读取文档中的表格结构，供前端渲染可编辑表单 */
  async getSpecTable(toolId: string, specMd: string = ''): Promise<SpecTable> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/spec-table`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ spec_md: specMd, with_summary: false }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /**
   * 流式精化文档节点（SSE）。
   *
   * 该模型思考阶段可长达 10~16 秒，期间若无任何反馈会被认为"卡住"。
   * 流式至少能在生成阶段实时显示内容，并配合计时器给出进度感。
   *
   * @param onToken 每次收到增量文本时回调
   */
  async refineSpecNodeStream(params: {
    toolId: string
    nodeId: string
    feedback: string
    /**
     * 当前文档全文，必填。
     *
     * 新建工具（占位 toolId）没有落盘副本，后端无从读取，缺了只能报
     * 「缺少 spec_md」；已注册工具传上来的也应是屏幕上这份，而非磁盘旧版，
     * 否则精化结果会把未保存的编辑覆盖掉。设为必填让漏传在编译期暴露。
     */
    specMd: string
    save?: boolean
    signal?: AbortSignal
  }, onToken?: (t: string) => void): Promise<RefineResult> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(params.toolId)}/refine-spec-node-stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        node_id: params.nodeId,
        feedback: params.feedback,
        spec_md: params.specMd,
        save: params.save ?? false,
      }),
      signal: params.signal,
    })
    if (!res.ok || !res.body) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }

    // 复用通用解析：服务端事件为 begin/token/retry/done/error，
    // token 载荷是 {"t": ...}；精化结果缺 outline/diff 即不可用，必须收到 done。
    const data = await _consumeSse(res, onToken, undefined, 'node_md', undefined, {
      tokenEvent: 'token',
      tokenField: 't',
      errorField: 'message',
      requireDone: true,
    })
    return data as unknown as RefineResult
  },

  /** 保存手工编辑后的 MD 规范文档
   * @param resyncParams 是否让后端随文档重算 param_meta/modes。
   *   改了输入规范表格时传 true（默认）；只动说明性段落传 false，
   *   避免后端把参数元数据重算一遍（解析不到时会走 LLM 提取，等于偷改语义）。 */
  async saveSpec(toolId: string, specMd: string, resyncParams = true, governance?: Partial<ToolGovernanceMeta>): Promise<{ saved: string }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/save-spec`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ spec_md: specMd, resync_params: resyncParams, governance }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 保存手工编辑后的工具代码 */
  async saveCode(toolId: string, code: string): Promise<{ saved: string }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/save-code`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 业务流程图（规范流程 + 业务标记，V6） */
  async businessFlow(toolId: string): Promise<import('@/types/business-flow').BusinessFlowGraph> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/business-flow`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 代码流程图（AST 调用图，保留未展示） */
  async flowchart(toolId: string): Promise<import('@/types/flowchart').FlowchartGraph> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/flowchart`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 代码历史版本列表（V4） */
  async listVersions(toolId: string): Promise<{ versions: Array<Record<string, unknown>> }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/versions`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 读取某个历史版本的代码（含与当前代码的 unified diff） */
  async getVersion(toolId: string, seq: number): Promise<{ seq: number; code: string; diff: string }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/versions/${seq}`)
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 回滚到指定历史版本（写前会先快照当前代码） */
  async rollbackVersion(toolId: string, seq: number): Promise<{ saved: string; rolled_back_to: number }> {
    const res = await fetch(
      `${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/versions/${seq}/rollback`,
      { method: 'POST' },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 保留 / 取消保留某个历史版本：pinned 版本不会被保留策略清理 */
  async pinVersion(toolId: string, seq: number, pinned: boolean): Promise<{ seq: number; pinned: boolean }> {
    const res = await fetch(
      `${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/versions/${seq}/pin`,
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
  async rebuildForkBase(toolId: string): Promise<{ files: number; base_available: boolean }> {
    const res = await fetch(
      `${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/fork-base`,
      { method: 'POST' },
    )
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** fork 状态（覆盖层）：是否内置、是否已有我的副本、上游是否有更新 */
  async getForkStatus(toolId: string): Promise<{
    is_builtin: boolean
    owner?: string
    is_owner: boolean
    has_copy: boolean
    forked: boolean
    forked_from: { forked_at: string; builtin_hash: string } | null
    upstream_changed: boolean
    base_available?: boolean
  }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/fork-status`)
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return res.json()
  },

  /** 上游 vs 本地副本的三方差异（fork 基准 → 上游 / 本地） */
  async forkDiff(toolId: string): Promise<{
    base_available: boolean
    files: Array<Record<string, unknown>>
  }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/fork-diff`)
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 把上游选中的文件同步到私有副本；本地改动默认受保护 */
  async forkSync(toolId: string, files: string[], force = false): Promise<{
    synced: string[]
    skipped: Array<Record<string, unknown>>
    conflicts: Array<Record<string, unknown>>
  }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/fork-sync`, {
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

  /** 把内置工具复制为我的私有副本（已存在则按当前内置重新复制） */
  async fork(toolId: string): Promise<{ forked: string; files: number }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/fork`, { method: 'POST' })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 丢弃我的副本，恢复为直接使用内置版本 */
  async discardFork(toolId: string): Promise<{ discarded: string }> {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/fork`, { method: 'DELETE' })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }))
      throw new Error(err.detail || `HTTP ${res.status}`)
    }
    return res.json()
  },

  /** 单独保存 Step1 的需求描述 / 参考代码（只传改过的字段，其余不动） */
  async saveStep1(
    toolId: string,
    fields: { demandMd?: string; referenceCode?: string }
  ): Promise<{ saved: string; written: string[] }> {
    const body: Record<string, string> = {}
    if (fields.demandMd !== undefined) body.demand_md = fields.demandMd
    if (fields.referenceCode !== undefined) body.reference_code = fields.referenceCode
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(toolId)}/save-step1`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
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
    tool_id: string
    code: string
    original_code: string
    current_spec: string
  }) {
    const res = await fetch(`${BASE_URL}/api/tool/${encodeURIComponent(params.tool_id)}/sync-spec-from-code`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        tool_id: params.tool_id,
        code: params.code,
        original_code: params.original_code,
        current_spec: params.current_spec,
      }),
    })
    if (!res.ok) { const err = await res.json().catch(() => ({ detail: res.statusText })); throw new Error(err.detail) }
    return res.json() as Promise<{ spec_md: string }>
  },
}
