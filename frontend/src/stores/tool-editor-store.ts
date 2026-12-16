import { toolDefaults, type ToolGovernanceMeta } from '@/types/resources'
import { useResourceStore } from './resource-store'
import { create } from 'zustand'
import { isControlledTool, toolApi, type ClarifyQuestion, type RefineSpecChatResult } from '@/services/api/tool'
import { confirmDialog } from '@/components/ui/confirm-dialog'

export function singleTestOnly(id: string | null, meta: ToolGovernanceMeta, saved: ToolGovernanceMeta) {
  return (isControlledTool(meta) || !meta.retryable) && (!id || (!isControlledTool(saved) && saved.retryable))
}

export type EditorStep = 1 | 2 | 3 | 4

/** 占位 toolId：新建工具尚未注册时使用，后端据此跳过注册项校验。 */
export const DRAFT_TOOL_ID = '_draft_'

/** 澄清问答合并进需求描述的固定标记（重复生成时按它替换旧块）。 */
const CLARIFY_BLOCK_MARKER = '\n\n## 需求澄清（与用户确认）\n'
const DEFAULT_CLARIFY_ANSWER = '由系统按最佳实践决定'

/** 一轮澄清：问题 + 该轮的回答 */
interface ClarifyRound {
  questions: ClarifyQuestion[]
  answers: Record<string, string>
}

/** 扁平化后的问答，用于请求下一轮 / 写入需求描述 */
interface ClarifyQA {
  question: string
  answer: string
  dimension?: string
}

/** 未回答的问题视为「按系统最佳实践决定」，与 UI 的「按你的判断」一致 */
function commitClarifyAnswers(round: ClarifyRound): ClarifyRound {
  const answers = { ...round.answers }
  for (const q of round.questions) {
    if (!(answers[q.id] || '').trim()) answers[q.id] = DEFAULT_CLARIFY_ANSWER
  }
  return { ...round, answers }
}

function flattenClarifyRounds(rounds: ClarifyRound[]): ClarifyQA[] {
  return rounds.flatMap((round) => round.questions.map((q) => ({
    question: q.question,
    answer: (round.answers[q.id] || '').trim() || DEFAULT_CLARIFY_ANSWER,
    dimension: q.dimension || '',
  })))
}

function clarifyQuestionKey(text: string): string {
  return (text || '')
    .replace(/[\s，。！？、；：,.!?;:"'“”‘’（）()[\]【】<>《》\-—]/g, '')
    .toLowerCase()
}

/** 拆出需求正文与末尾的确认块；base 用于判断「需求正文是否被改过」 */
function splitClarifyBlock(text: string): { base: string; hasBlock: boolean } {
  const idx = text.indexOf(CLARIFY_BLOCK_MARKER)
  if (idx < 0) return { base: text.trimEnd(), hasBlock: false }
  return { base: text.slice(0, idx).trimEnd(), hasBlock: true }
}

/** 解析需求描述里已有的确认块，避免重新生成时丢掉上一版确认过的答案 */
function parseClarifyBlock(description: string): ClarifyQA[] {
  const markerAt = description.indexOf(CLARIFY_BLOCK_MARKER)
  if (markerAt < 0) return []
  const block = description.slice(markerAt + CLARIFY_BLOCK_MARKER.length)
  const out: ClarifyQA[] = []
  let current: ClarifyQA | null = null
  for (const line of block.split('\n')) {
    const qMatch = line.match(/^- 问：(.*)$/)
    if (qMatch) {
      current = { question: qMatch[1].trim(), answer: '' }
      out.push(current)
      continue
    }
    const aMatch = line.match(/^\s+答：(.*)$/)
    if (aMatch && current) current.answer = aMatch[1].trim()
  }
  return out
}

function mergeClarifyBlock(description: string, qa: ClarifyQA[]): string {
  const base = description.split(CLARIFY_BLOCK_MARKER)[0].trimEnd()
  // 旧块里的答案保留；同问题的新闻答以后者为准（支持回改后重新生成）
  const mergedMap = new Map<string, ClarifyQA>()
  for (const item of [...parseClarifyBlock(description), ...qa]) {
    const key = clarifyQuestionKey(item.question)
    if (!key) continue
    mergedMap.set(key, item)
  }
  const merged = [...mergedMap.values()]
  if (!merged.length) return description
  const lines = merged.map((item) =>
    `- 问：${item.question}\n  答：${item.answer || DEFAULT_CLARIFY_ANSWER}`)
  return `${base}${CLARIFY_BLOCK_MARKER}` +
    '以下信息已与用户确认，**优先级高于上方描述中的模糊表述**；' +
    '若前后回答冲突，以靠后的回答为准：\n\n' +
    lines.join('\n')
}

function buildSpecChatSummary(result: RefineSpecChatResult): string {
  const parts: string[] = []
  if (result.changed_nodes?.length) parts.push(`已修改：${result.changed_nodes.join('、')}`)
  if (result.removed_nodes?.length) parts.push(`已移除：${result.removed_nodes.join('、')}`)
  if (!result.changed) parts.push('本轮未修改文档')
  if (result.note) parts.push(result.note)
  return parts.join('\n') || '本轮未修改文档'
}

// 保存策略：手动保存（点击保存按钮或 Ctrl/Cmd+S）。
// 不做自动保存，是因为工具代码改动会直接影响已发布的工具，
// 应让使用者明确确认后再落盘，并提供可回退的时机。

export interface DebugRound {
  round: number
  stdout: string
  stderr: string
  success: boolean
  analysis: string
  code?: string
}

interface ToolEditorState {
  governance: ToolGovernanceMeta
  baselineGovernance: ToolGovernanceMeta
  boundsDraft: string | null
  governanceError: string
  setGovernance: (value: ToolGovernanceMeta, error?: string, boundsDraft?: string | null) => void
  step: EditorStep
  description: string
  referenceCode: string
  generatedMd: string
  generatedCode: string
  tags: string[]
  params: Array<{name: string; type: string; required: boolean; default?: string | null; desc: string; mode?: string}>
  /** 多模式：模式列表 */
  modes: Array<{id: string; name: string; desc?: string}>
  /** 当前测试/调试选中的模式 id（单模式工具为空字符串） */
  selectedMode: string
  testInputs: Record<string, string>
  testOutput: { stdout: string; stderr: string; exit_code: number; success: boolean } | null
  registeredId: string | null
  // ── 编辑已有工具模式 ──
  // editingToolId 非空表示当前是在编辑一个已发布的工具（而非新建），
  // 注册时应覆盖该工具，而不是创建新条目。
  editingToolId: string | null
  editingToolName: string
  // 进入编辑时快照的原始代码，用于「同步代码改动到文档」时做 diff
  baselineCode: string
  // 进入编辑时快照的原始 MD
  baselineMd: string
  // Step1 需求描述 / 参考代码的基线（编辑已有工具时从详情载入）。
  // 每个字段各自与基线比较 → 各步可独立保存，互不牵连。
  baselineDescription: string
  baselineReference: string
  // ── 手动保存 ──
  // 'idle' 无改动 | 'dirty' 有改动未保存 | 'saving' 保存中
  // | 'saved' 已保存 | 'error' 保存失败
  saveState: 'idle' | 'dirty' | 'saving' | 'saved' | 'error'
  saveError: string | null
  isGenerating: boolean
  /** 生成过程中的阶段提示（如"正在生成标签…"），来自后端 status 事件 */
  genStatus: string
  isTesting: boolean
  isAutoDebugging: boolean
  abortController: AbortController | null
  testAbortController: AbortController | null
  error: string | null
  debugRounds: DebugRound[]
  debugStream: string
  reasoningStream: string  // 模型思考过程（reasoning 事件累加）
  generationAbort: AbortController | null
  // ── 生成前的需求澄清（按轮存储，最后一轮是当前可编辑轮）──
  clarifyRounds: ClarifyRound[]
  clarifyMaxRounds: number
  /** 澄清请求的客户端兜底超时（后端配置 + 30s；默认 210s） */
  clarifyTimeoutMs: number
  /** 主调用 + JSON 重试均失败：需要用户选择重试或直接生成 */
  clarifyFailed: boolean
  /** 确认块对应的需求正文前缀；正文改了但前缀未变 → 旧答案仍有效 */
  clarifyBase: string
  /** 问题对应的 description 快照；description 变化后重新从第 1 轮开始 */
  clarifyFor: string
  isClarifying: boolean
  clarifyError: string | null
  /** 非错误的提示（如「旧确认记录已失效」） */
  clarifyNotice: string
  /** 澄清阶段的模型思考流（reasoning 事件累加，Step1 思考面板用） */
  clarifyReasoning: string
  /** 澄清流式阶段提示（如「返回内容不是合法 JSON，正在重试…」），来自 status 事件 */
  clarifyStatus: string
  /** 澄清正文已接收字符数：模型不返回思考时的进度兜底 */
  clarifyChars: number
  // ── 生成后的对话式纠偏 ──
  specChatMessages: Array<{ role: 'user' | 'assistant'; content: string }>
  isRefiningSpec: boolean
  refineProgress: string
  refineAbort: AbortController | null
  /** 最近 5 版 MD，用于「撤销本次修改」 */
  specUndo: string[]

  setDescription: (text: string) => void
  setReferenceCode: (code: string) => void
  setGeneratedMd: (md: string) => void
  setGeneratedCode: (code: string) => void
  setTags: (tags: string[]) => void
  addTag: (tag: string) => void
  removeTag: (tag: string) => void
  setTestInput: (key: string, value: string) => void
  setSelectedMode: (mode: string) => void
  setClarifyAnswer: (id: string, answer: string) => void
  /** 点「生成 MD 文档」：重置轮次并请求第 1 轮澄清 */
  generateSpec: () => Promise<void>
  /** 请求指定轮次的澄清；history 为此前所有轮次已确认的问答 */
  requestClarify: (round: number, history: ClarifyQA[]) => Promise<void>
  /** 读取后端澄清超时，设置客户端「超时 + 30s」兜底 */
  loadClarifyTimeout: () => Promise<void>
  /** 澄清失败后重试：保留已完成轮次，只重试失败的那一轮 */
  retryClarify: () => Promise<void>
  /** 确认当前轮：请求下一轮；已是最后一轮则直接生成 */
  confirmClarifyRound: () => Promise<void>
  /** 回改第 index 轮：清空后续轮次，重新可编辑 */
  editClarifyRound: (index: number) => Promise<void>
  /** 清空所有轮次，重新从第 1 轮开始 */
  restartClarify: () => Promise<void>
  /** 保留已答内容，跳过剩余轮次直接生成 */
  skipClarify: () => Promise<void>
  /** 实际调用 generate-spec；qa 为空时按当前轮次组装 */
  runSpecGeneration: (qa?: ClarifyQA[]) => Promise<void>
  /** 对话式纠偏：按用户自然语言修改整篇文档 */
  sendSpecChat: (text: string) => Promise<void>
  stopRefiningSpec: () => void
  undoSpecChange: () => void
  generateCode: () => Promise<void>
  stopGeneration: () => void
  runTest: (files?: File[]) => Promise<void>
  stopTest: () => void
  autoDebug: (files?: File[]) => Promise<void>
  stopAutoDebug: () => void
  registerTool: () => Promise<void>
  setStep: (step: EditorStep) => void
  prefill: (text: string, referenceCode?: string) => void
  /** 依据手工微调后的代码，让 AI 反向更新 MD 规范文档 */
  syncSpecFromCode: () => Promise<void>
  /** 后台预生成人话摘要（不阻塞界面），结果由后端缓存 */
  prefetchSummaries: () => Promise<void>
  /** 编辑内容变更后调用：仅标记「有未保存改动」，不自动落盘 */
  notifyEdit: () => void
  /** 保存当前所有已改动的字段（点击全局保存按钮 / Ctrl+S 时调用） */
  flushSave: () => Promise<void>
  /** 只保存某一步的改动：step1=需求描述+参考代码，spec=规范文档，code=代码 */
  savePart: (part: 'step1' | 'spec' | 'code') => Promise<void>
  /** 各步的独立脏标记，供分步保存按钮显示状态 */
  dirtyParts: () => { step1: boolean; spec: boolean; code: boolean }
  /** 当前是否存在未保存的改动 */
  hasUnsavedChanges: () => boolean
  /** 编辑一个已发布的工具：带齐现有 MD/代码，从「审阅」步（step 2）开始 */
  prefillFromTool: (opts: {
    governance?: ToolGovernanceMeta
    toolId: string
    toolName: string
    description: string
    specMd: string
    code: string
    tags?: string[]
    params?: Array<{name: string; type: string; required: boolean; default?: string | null; desc: string}>
    referenceCode?: string
  }) => void
  reset: () => void
}

export const useToolEditorStore = create<ToolEditorState>((set, get) => ({
  step: 1, description: '', referenceCode: '', generatedMd: '', generatedCode: '', tags: [],
  params: [], modes: [], selectedMode: '', testInputs: {}, testOutput: null, registeredId: null,
  isGenerating: false, genStatus: '', isTesting: false, isAutoDebugging: false, abortController: null, testAbortController: null, error: null,
  debugRounds: [], debugStream: '', reasoningStream: '', generationAbort: null,
  editingToolId: null, editingToolName: '', baselineCode: '', baselineMd: '', governance: toolDefaults, baselineGovernance: toolDefaults, governanceError: '', boundsDraft: null,
  baselineDescription: '', baselineReference: '',
  saveState: 'idle', saveError: null,
  clarifyRounds: [], clarifyMaxRounds: 3, clarifyTimeoutMs: 210_000,
  clarifyFailed: false,
  clarifyBase: '', clarifyFor: '', isClarifying: false, clarifyError: null, clarifyNotice: '',
  clarifyReasoning: '', clarifyStatus: '', clarifyChars: 0,
  specChatMessages: [], isRefiningSpec: false, refineProgress: '', refineAbort: null, specUndo: [],

  // 四个可编辑字段共用同一条脏标记刷新逻辑。
  // 放在 setter 里而不是要求每个调用方记得补一句 notifyEdit()：
  // 漏一次就是「改了但界面显示无改动」，这类遗漏很难发现。
  // notifyEdit 仍保留给非 setter 的改动路径（如程序化改写代码）使用。
  setDescription: (text) => { set({ description: text }); get().notifyEdit() },
  setReferenceCode: (code) => { set({ referenceCode: code }); get().notifyEdit() },
  setGovernance: (governance, governanceError = '', boundsDraft = get().boundsDraft) => {
    set({ governance, governanceError, boundsDraft })
    get().notifyEdit()
  },
  setGeneratedMd: (md) => { set({ generatedMd: md }); get().notifyEdit() },
  setGeneratedCode: (code) => { set({ generatedCode: code }); get().notifyEdit() },
  setTags: (tags) => set({ tags }),
  addTag: (tag) => set((s) => ({ tags: s.tags.includes(tag) ? s.tags : [...s.tags, tag] })),
  removeTag: (tag) => set((s) => ({ tags: s.tags.filter(t => t !== tag) })),
  setStep: (step) => set({ step }),
  setTestInput: (key, value) => set((s) => ({ testInputs: { ...s.testInputs, [key]: value } })),
  setSelectedMode: (mode) => set({ selectedMode: mode }),
  setClarifyAnswer: (id, answer) => set((s) => {
    const rounds = s.clarifyRounds
    if (!rounds.length) return {}
    const last = rounds[rounds.length - 1]
    return {
      clarifyRounds: [
        ...rounds.slice(0, -1),
        { ...last, answers: { ...last.answers, [id]: answer } },
      ],
    }
  }),

  // 手工微调代码后，让 AI 依据代码改动反向更新 MD 规范文档，
  // 实现「文档 → 代码 → 文档」的双向闭环。
  syncSpecFromCode: async () => {
    const { editingToolId, generatedCode, baselineCode, generatedMd } = get()
    if (!editingToolId) {
      set({ error: '仅支持编辑已有工具时同步；请先注册该工具' })
      return
    }
    if (generatedCode.trim() === baselineCode.trim()) {
      set({ error: '代码尚未修改，无需同步' })
      return
    }
    set({ isGenerating: true, error: null })
    try {
      const result = await toolApi.syncSpecFromCode({
        tool_id: editingToolId,
        code: generatedCode,
        original_code: baselineCode,
        current_spec: generatedMd,
      })
      const nextMd = result.spec_md || generatedMd
      // 两个基线一起推进：后端这个接口在返回前已经把新文档**落盘**了
      // （还顺带重算了 param_meta），若只推进 baselineCode，界面会一直
      // 挂着「文档未保存」，再点保存又把同一份文档重写一遍。
      set({
        generatedMd: nextMd,
        baselineCode: generatedCode,
        baselineMd: nextMd,
        isGenerating: false,
      })
      get().notifyEdit()
    } catch (e) {
      set({ error: String(e), isGenerating: false })
    }
  },

  // ── 手动保存 ──
  // 编辑内容变更后只标记「有未保存改动」，不自动落盘；
  // 由使用者点击保存按钮或按 Ctrl/Cmd+S 显式保存。
  //
  // 脏标记按「字段」而不是整体一份：需求描述、参考代码、规范文档、代码
  // 各自与各自基线比较。这样保存某一步只提交那一步的内容——此前只有一份
  // 全局 saveState，点保存会把文档和代码一起整包 POST，
  // 而这两者各有独立的后端端点，没必要互相牵连。
  notifyEdit: () => {
    const s = get()
    if (!s.editingToolId) return
    const d = s.dirtyParts()
    set({ saveState: d.step1 || d.spec || d.code ? 'dirty' : 'idle' })
  },

  dirtyParts: () => {
    const s = get()
    if (!s.editingToolId) return { step1: false, spec: false, code: false }
    return {
      step1: s.description !== s.baselineDescription || s.referenceCode !== s.baselineReference,
      spec: s.generatedMd !== s.baselineMd || !!s.governanceError || JSON.stringify(s.governance) !== JSON.stringify(s.baselineGovernance),
      code: s.generatedCode !== s.baselineCode,
    }
  },

  /**
   * 只保存某一步。
   *
   * 关键差异：规范文档这一步会告知后端是否需要重算 param_meta ——
   * 只有本次确实改了内容才重算（后端会确定性解析输入规范表格），
   * 而「只改了描述」这种说明性改动不该惊动参数元数据。
   */
  savePart: async (part) => {
    const s = get()
    const toolId = s.editingToolId
    if (!toolId) return
    const d = s.dirtyParts()
    set({ saveError: null })

    const fail = (msg: string) => set({ saveState: 'error', saveError: msg })

    // 保存成功后把该字段基线推进，再按剩余脏字段回写 saveState。
    // 注意不能在 set 的 updater 里调 dirtyParts()——它内部读 get()，
    // updater 执行时拿到的还是旧状态，会算出错误的脏标记。
    const settle = () => {
      const r = get().dirtyParts()
      set({ saveState: r.step1 || r.spec || r.code ? 'dirty' : 'saved' })
    }

    try {
      if (part === 'step1') {
        if (!d.step1) return
        const fields: { demandMd?: string; referenceCode?: string } = {}
        if (s.description !== s.baselineDescription) fields.demandMd = s.description
        if (s.referenceCode !== s.baselineReference) fields.referenceCode = s.referenceCode
        await toolApi.saveStep1(toolId, fields)
        set({ baselineDescription: s.description, baselineReference: s.referenceCode })
        settle()
        return
      }
      if (part === 'spec') {
        if (!d.spec) return
        if (!s.generatedMd.trim() && s.baselineMd.trim()) throw new Error('文档内容不能为空')
        if (s.governanceError) throw new Error(s.governanceError)
        await toolApi.saveSpec(toolId, s.generatedMd, s.generatedMd !== s.baselineMd, s.governance)
        void useResourceStore.getState().fetchToolsFromApi()
        set({ baselineMd: s.generatedMd, baselineGovernance: s.governance })
        settle()
        return
      }
      if (!d.code || !s.generatedCode.trim()) return
      await toolApi.saveCode(toolId, s.generatedCode)
      set({ baselineCode: s.generatedCode })
      settle()
    } catch (e) {
      fail(String(e))
    }
  },

  flushSave: async () => {
    const s = get()
    if (!s.editingToolId) return

    const d = s.dirtyParts()
    if (!d.step1 && !d.spec && !d.code) {
      set({ saveState: 'idle' })
      return
    }

    set({ saveState: 'saving', saveError: null })

    const toolId = s.editingToolId
    const md = s.generatedMd
    const code = s.generatedCode
    const errs: string[] = []

    try {
      if (d.step1) {
        const fields: { demandMd?: string; referenceCode?: string } = {}
        if (s.description !== s.baselineDescription) fields.demandMd = s.description
        if (s.referenceCode !== s.baselineReference) fields.referenceCode = s.referenceCode
        await toolApi.saveStep1(toolId, fields)
        set((cur) => ({ baselineDescription: cur.description, baselineReference: cur.referenceCode }))
      }
    } catch (e) { errs.push(`需求描述: ${String(e)}`) }
    try {
      if (d.spec) {
        if (!md.trim() && s.baselineMd.trim()) throw new Error('文档内容不能为空')
        if (s.governanceError) throw new Error(s.governanceError)
        await toolApi.saveSpec(toolId, md, s.generatedMd !== s.baselineMd, s.governance)
        void useResourceStore.getState().fetchToolsFromApi()
        set({ baselineMd: md, baselineGovernance: s.governance })
      }
    } catch (e) { errs.push(`文档: ${String(e)}`) }
    try {
      if (d.code && code.trim()) {
        await toolApi.saveCode(toolId, code)
        set({ baselineCode: code })
      }
    } catch (e) { errs.push(`代码: ${String(e)}`) }

    if (errs.length) {
      set({ saveState: 'error', saveError: errs.join('；') })
      return
    }
    // 保存成功后推进各字段基线，使「未保存」标记消失
    set({ saveState: 'idle', saveError: null })
  },

  hasUnsavedChanges: () => {
    const d = get().dirtyParts()
    return d.step1 || d.spec || d.code
  },

  prefill: (text: string, refCode?: string) => set({
    step: 1, description: text, referenceCode: refCode || '', generatedMd: '', generatedCode: '', tags: [],
    testInputs: {}, testOutput: null, registeredId: null, error: null,
    debugRounds: [], debugStream: '', params: [], modes: [], selectedMode: '',
    editingToolId: null, editingToolName: '', baselineCode: '', baselineMd: '', governance: toolDefaults, baselineGovernance: toolDefaults, governanceError: '', boundsDraft: null,
    baselineDescription: '', baselineReference: '',
  saveState: 'idle', saveError: null,
  clarifyRounds: [], clarifyMaxRounds: 3, clarifyBase: splitClarifyBlock(text).base, clarifyFailed: false, clarifyFor: '', isClarifying: false, clarifyError: null, clarifyNotice: '',
  clarifyReasoning: '', clarifyStatus: '', clarifyChars: 0,
  specChatMessages: [], isRefiningSpec: false, refineProgress: '', refineAbort: null, specUndo: [],
  }),

  // 编辑已发布工具：保留现有 MD 与代码，直接从 step 2（审阅）开始，
  // 避免每次微调都被迫从「重新描述需求」走一遍。
  prefillFromTool: ({ governance = toolDefaults, toolId, toolName, description, specMd, code, tags = [], params = [], referenceCode = '' }) => {
    const inputs: Record<string, string> = {}
    params.forEach((p) => { inputs[p.name] = p.default || '' })
    set({
      step: 2,
      editingToolId: toolId,
      editingToolName: toolName,
      description: description || toolName,
      referenceCode,
      baselineDescription: description || toolName,
      baselineReference: referenceCode,
      generatedMd: specMd,
      generatedCode: code,
      baselineCode: code,
      baselineMd: specMd, governance, baselineGovernance: governance, governanceError: '', boundsDraft: null,
      tags,
      params,
      testInputs: inputs,
      testOutput: null,
      registeredId: toolId,
      error: null,
      debugRounds: [],
      debugStream: '',
      isGenerating: false,
      isTesting: false,
      isAutoDebugging: false,
      clarifyRounds: [], clarifyMaxRounds: 3,
      clarifyBase: splitClarifyBlock(description || toolName).base,
      clarifyFailed: false,
      clarifyFor: '', isClarifying: false, clarifyError: null, clarifyNotice: '',
      clarifyReasoning: '', clarifyStatus: '', clarifyChars: 0,
      specChatMessages: [], isRefiningSpec: false, refineProgress: '', refineAbort: null, specUndo: [],
    })
  },

  reset: () => set({
    step: 1, description: '', referenceCode: '', generatedMd: '', generatedCode: '', tags: [],
    testInputs: {}, testOutput: null, registeredId: null,
    isGenerating: false, genStatus: '', isTesting: false, isAutoDebugging: false,
    error: null, debugRounds: [], debugStream: '', params: [], modes: [], selectedMode: '',
    reasoningStream: '', generationAbort: null,
    editingToolId: null, editingToolName: '', baselineCode: '', baselineMd: '', governance: toolDefaults, baselineGovernance: toolDefaults, governanceError: '', boundsDraft: null,
  baselineDescription: '', baselineReference: '',
  saveState: 'idle', saveError: null,
  clarifyRounds: [], clarifyMaxRounds: 3, clarifyBase: '', clarifyFailed: false, clarifyFor: '', isClarifying: false, clarifyError: null, clarifyNotice: '',
  clarifyReasoning: '', clarifyStatus: '', clarifyChars: 0,
  specChatMessages: [], isRefiningSpec: false, refineProgress: '', refineAbort: null, specUndo: [],
  }),

  /**
   * 点「生成 MD 文档」：重置轮次并请求第 1 轮澄清。
   * 有缺失信息 → 停在 Step1 逐轮问答；描述已足够具体 → 直接生成。
   */
  generateSpec: async () => {
    const s = get()
    if (!s.description.trim() || s.isClarifying || s.isGenerating) return
    const { base, hasBlock } = splitClarifyBlock(s.description)
    if (hasBlock && base !== s.clarifyBase) {
      // 用户在确认块之前改了需求 → 旧答案不再适用，先移除旧块再重新澄清
      set({
        description: base,
        clarifyRounds: [], clarifyMaxRounds: 3,
        clarifyBase: base, clarifyFor: base,
        clarifyFailed: false,
        clarifyError: null,
        clarifyNotice: '需求描述已修改，旧的确认记录已失效，已重新澄清。',
        error: null,
      })
    } else {
      set({
        clarifyRounds: [], clarifyMaxRounds: 3,
        clarifyBase: base, clarifyFor: s.description,
        clarifyFailed: false,
        clarifyError: null, clarifyNotice: '', error: null,
      })
    }
    await get().requestClarify(1, [])
  },

  loadClarifyTimeout: async () => {
    try {
      const cfg = await toolApi.getClarifyConfig()
      const seconds = Number(cfg.timeout_seconds)
      if (Number.isFinite(seconds) && seconds > 0) {
        set({ clarifyTimeoutMs: Math.round(seconds * 1000) + 30_000 })
      }
    } catch {
      // 读取失败沿用默认 210s，不影响澄清功能
    }
  },

  requestClarify: async (round, history) => {
    const { description, referenceCode } = get()
    if (!description.trim() || get().isClarifying) return

    const abort = new AbortController()
    let timedOut = false
    const timer = window.setTimeout(() => {
      timedOut = true
      abort.abort()
    }, get().clarifyTimeoutMs)
    set({
      isClarifying: true, clarifyError: null, clarifyFailed: false,
      error: null,
      // 新一轮澄清：上一轮的思考/阶段文本不再适用
      clarifyReasoning: '', clarifyStatus: '', clarifyChars: 0,
      generationAbort: abort,
    })
    try {
      // 流式澄清：思考与正文增量实时显示，done 载荷与 JSON 端点完全一致
      const result = await toolApi.clarifySpecStream(
        { description, referenceCode, clarifications: history, round },
        (token) => set((s) => ({ clarifyReasoning: s.clarifyReasoning + token })),
        (token) => set((s) => ({
          clarifyChars: s.clarifyChars + token.length,
          // 正文开始输出即代表阶段切换完成（重试提示不再适用）
          clarifyStatus: '',
        })),
        (message) => set({ clarifyStatus: message }),
        abort.signal,
      )
      const questions = result.questions || []
      const timeoutMessage = '澄清请求超时，请重试或直接生成文档。'
      const failed = Boolean(result.clarify_failed || result.timed_out)
      set({
        isClarifying: false, generationAbort: null,
        clarifyFor: description,
        clarifyMaxRounds: result.max_rounds || get().clarifyMaxRounds,
        clarifyFailed: failed,
        clarifyError: failed
          ? (result.timed_out
              ? timeoutMessage
              : '澄清模型暂时不可用，未能生成澄清问题。请重试或直接生成文档。')
          : result.degraded
            ? '澄清模型暂时不可用，已用通用问题兜底；可点「重试澄清」或直接生成文档。'
            : null,
      })
      if (failed) return
      if (questions.length > 0 && !result.capped) {
        set((s) => ({
          clarifyRounds: [...s.clarifyRounds, { questions, answers: {} }],
        }))
        return
      }
      await get().runSpecGeneration(history)
    } catch (e) {
      if (abort.signal.aborted) {
        set({
          isClarifying: false, generationAbort: null,
          clarifyFailed: timedOut,
          clarifyError: timedOut
            ? '澄清请求超时，请重试或直接生成文档。'
            : null,
        })
        return
      }
      // 澄清失败不再静默生成：显式告知并让用户选择重试/直接生成
      set({
        isClarifying: false, generationAbort: null,
        clarifyFailed: true,
        clarifyError: `需求澄清失败：${String(e)}`,
      })
    } finally {
      window.clearTimeout(timer)
    }
  },

  retryClarify: async () => {
    const s = get()
    if (s.isClarifying || s.isGenerating) return
    if (s.clarifyFor !== s.description) {
      await get().generateSpec()
      return
    }
    const failed = s.clarifyFailed
    set({ clarifyFailed: false, clarifyError: null })
    const rounds = s.clarifyRounds
    if (failed) {
      // 失败轮没有进入 clarifyRounds：保留已完成轮次，重试下一轮
      if (!rounds.length) {
        await get().requestClarify(1, [])
        return
      }
      const committed = [
        ...rounds.slice(0, -1),
        commitClarifyAnswers(rounds[rounds.length - 1]),
      ]
      set({ clarifyRounds: committed })
      await get().requestClarify(
        committed.length + 1, flattenClarifyRounds(committed))
      return
    }
    // 有效 JSON 但漏问的兜底轮：重试当前这一轮，保留前面轮次
    const historyRounds = rounds.length ? rounds.slice(0, -1) : []
    set({ clarifyRounds: historyRounds })
    await get().requestClarify(
      Math.max(1, historyRounds.length + 1),
      flattenClarifyRounds(historyRounds),
    )
  },

  confirmClarifyRound: async () => {
    const s = get()
    if (s.isClarifying || s.isGenerating) return
    if (s.clarifyFor !== s.description) {
      await get().generateSpec()
      return
    }
    const rounds = s.clarifyRounds
    if (!rounds.length) {
      await get().generateSpec()
      return
    }
    // 未答问题落成「按最佳实践决定」，保证折叠摘要与最终需求一致
    const committed = [
      ...rounds.slice(0, -1),
      commitClarifyAnswers(rounds[rounds.length - 1]),
    ]
    const qa = flattenClarifyRounds(committed)
    set({ clarifyRounds: committed })
    if (committed.length >= s.clarifyMaxRounds) {
      await get().runSpecGeneration(qa)
      return
    }
    await get().requestClarify(committed.length + 1, qa)
  },

  editClarifyRound: async (index) => {
    const s = get()
    if (s.isClarifying || s.isGenerating) return
    if (index < 0 || index >= s.clarifyRounds.length - 1) return
    const discard = s.clarifyRounds.length - 1 - index
    const ok = await confirmDialog({
      title: `修改第 ${index + 1} 轮回答？`,
      description: `修改后会清空后续 ${discard} 轮已确认的问答，并重新检查。`,
      confirmText: '修改并重新检查',
    })
    if (!ok) return
    set({
      clarifyRounds: s.clarifyRounds.slice(0, index + 1),
      clarifyError: null,
    })
  },

  restartClarify: async () => {
    const s = get()
    if (s.isClarifying || s.isGenerating) return
    // 显式重新开始：旧确认块必须从描述里移除，否则后端仍会把它当成已确认
    const { base } = splitClarifyBlock(s.description)
    set({
      description: base,
      clarifyRounds: [], clarifyMaxRounds: 3,
      clarifyBase: base, clarifyFor: base,
      clarifyFailed: false,
      clarifyError: null,
      clarifyNotice: '已清空旧答案，重新开始澄清。',
    })
    await get().requestClarify(1, [])
  },

  skipClarify: async () => {
    const s = get()
    if (s.isClarifying || s.isGenerating) return
    const rounds = s.clarifyRounds
    const committed = rounds.length
      ? [...rounds.slice(0, -1), commitClarifyAnswers(rounds[rounds.length - 1])]
      : []
    set({
      clarifyRounds: committed,
      clarifyFor: s.description,
      clarifyFailed: false,
      clarifyError: null,
    })
    await get().runSpecGeneration(flattenClarifyRounds(committed))
  },

  runSpecGeneration: async (qa) => {
    if (get().isGenerating) return
    const { description, referenceCode, clarifyRounds } = get()
    if (!description.trim()) return
    const flat = qa ?? flattenClarifyRounds(clarifyRounds)
    const base = splitClarifyBlock(description).base
    // 确认过的问答写进需求描述：保存/注册/下次编辑都自然带着这份记录
    const merged = mergeClarifyBlock(description, flat)

    const abort = new AbortController()
    set({
      isGenerating: true, isClarifying: false, genStatus: '', error: null,
      // 澄清阶段的提示只属于 Step1；进入生成后必须清掉，不能漏到 Step2
      clarifyError: null, clarifyNotice: '', clarifyFailed: false,
      clarifyReasoning: '', clarifyStatus: '', clarifyChars: 0,
      generatedMd: '', reasoningStream: '', step: 2, generationAbort: abort,
      // 新文档：上一份文档的对话记录与撤销栈不再适用
      specChatMessages: [], specUndo: [], isRefiningSpec: false,
      refineAbort: null, refineProgress: '',
    })
    try {
      const result = await toolApi.generateSpec(
        merged, referenceCode,
        (token) => set((s) => ({ generatedMd: s.generatedMd + token })),
        (token) => set((s) => ({ reasoningStream: s.reasoningStream + token })),
        abort.signal,
        (message) => set({ genStatus: message }),
      )
      set({
        generatedMd: result.spec_md, tags: result.tags || [],
        isGenerating: false, genStatus: '', generationAbort: null,
        clarifyBase: base,
        ...(flat.length
          ? { description: merged, clarifyFor: merged }
          : {}),
      })
      // 需求描述被追加了澄清记录：已注册工具需要提示「未保存」。
      if (flat.length && get().editingToolId) get().notifyEdit()
      // 文档生成后，后台预生成「人话摘要」。
      // 摘要需调用推理模型，实测约 30 秒——不能并入主流程（会让生成文档
      // 从 27 秒变成 57 秒，产生卡死感）。因此这里后台静默发起，
      // 结果由后端按文档内容缓存；使用者点开概览时通常已就绪。
      void get().prefetchSummaries()
    } catch (e) {
      if (abort.signal.aborted) {
        set({ isGenerating: false, generationAbort: null })
        return
      }
      set({ error: String(e), isGenerating: false, generationAbort: null })
    }
  },

  /** 对话式纠偏：整篇更新，done 后自动应用，旧版本进撤销栈 */
  sendSpecChat: async (text) => {
    const content = text.trim()
    if (!content) return
    const s = get()
    if (!s.generatedMd.trim() || s.isRefiningSpec || s.isGenerating) return

    const history = [...s.specChatMessages, { role: 'user' as const, content }]
    const abort = new AbortController()
    set({
      specChatMessages: history, isRefiningSpec: true,
      refineProgress: '', refineAbort: abort, error: null,
    })
    let received = 0
    try {
      const result = await toolApi.refineSpecChat(
        {
          toolId: s.editingToolId || DRAFT_TOOL_ID,
          specMd: s.generatedMd,
          messages: history,
        },
        (token) => {
          received += token.length
          set({ refineProgress: String(received) })
        },
        abort.signal,
      )
      const prevMd = s.generatedMd
      const changed = Boolean(result.changed && result.updated_md)
      set((cur) => ({
        isRefiningSpec: false, refineAbort: null, refineProgress: '',
        specChatMessages: [...cur.specChatMessages, {
          role: 'assistant', content: buildSpecChatSummary(result),
        }],
        ...(changed
          ? {
              generatedMd: result.updated_md,
              specUndo: [...cur.specUndo, prevMd].slice(-5),
            }
          : {}),
      }))
      if (changed) get().notifyEdit()
    } catch (e) {
      if (abort.signal.aborted) {
        set({ isRefiningSpec: false, refineAbort: null, refineProgress: '' })
        return
      }
      set((cur) => ({
        isRefiningSpec: false, refineAbort: null, refineProgress: '',
        specChatMessages: [...cur.specChatMessages, {
          role: 'assistant', content: `本轮修改失败：${String(e)}`,
        }],
      }))
    }
  },

  stopRefiningSpec: () => {
    get().refineAbort?.abort()
    set({ isRefiningSpec: false, refineAbort: null, refineProgress: '' })
  },

  undoSpecChange: () => {
    const { specUndo } = get()
    if (!specUndo.length) return
    const prev = specUndo[specUndo.length - 1]
    set((cur) => ({
      specUndo: cur.specUndo.slice(0, -1),
      generatedMd: prev,
      specChatMessages: [...cur.specChatMessages, {
        role: 'assistant', content: '已撤销上一步修改。',
      }],
    }))
    get().notifyEdit()
  },

  stopGeneration: () => {
    const { generationAbort } = get()
    generationAbort?.abort()
    set({
      isGenerating: false, isClarifying: false,
      generationAbort: null, genStatus: '',
    })
  },

  // 后台预生成摘要：不设置 isGenerating，避免阻塞界面交互
  prefetchSummaries: async () => {
    const { generatedMd, editingToolId } = get()
    if (!generatedMd.trim()) return
    try {
      await toolApi.getSpecOutline(editingToolId || DRAFT_TOOL_ID, generatedMd, true)
    } catch {
      // 预生成失败无需打扰使用者：点开概览时可手动重试
    }
  },

  generateCode: async () => {
    const { generatedMd } = get()
    if (!generatedMd.trim()) return

    // 生成会整份覆写代码：若第 3 步已有手工微调且尚未保存，先确认。
    // 以前点一下就把没保存的代码连同参数表一起清掉，没有任何提示。
    const s = get()
    if (s.editingToolId && s.generatedCode.trim() && s.generatedCode !== s.baselineCode) {
      const ok = await confirmDialog({
        title: '丢弃未保存的代码并重新生成？',
        description: '重新生成会覆盖当前那份经过手工修改、且尚未保存的代码。想保留的话请先取消并点「保存代码」。',
        confirmText: '丢弃并重新生成',
        danger: true,
      })
      if (!ok) return
    }

    const abort = new AbortController()
    // 即刻切到第 3 步（与 AgentEditor 一致）：点击有响应，代码在核验页内
    // 流式长出。此前停留在第 2 步，靠一个要滚到页面底部才可见的 pre 显示
    // 进度，长文档下观感如同无响应。
    //
    // 这里刻意直接 set 而不是走 setGeneratedCode：生成/调试覆写代码不是
    // 使用者的编辑，不该被打上「未保存」标记。
    set({ isGenerating: true, error: null, generatedCode: '', reasoningStream: '', step: 3, generationAbort: abort })
    try {
      const result = await toolApi.generateCode(
        generatedMd,
        (token) => set((s) => ({ generatedCode: s.generatedCode + token })),
        (token) => set((s) => ({ reasoningStream: s.reasoningStream + token })),
        abort.signal,
      )
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      const params: any[] = result.params || []
      const modes = result.modes || []
      const inputs: Record<string, string> = {}
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      params.forEach((p: any) => { inputs[p.name] = p.default || '' })
      set({
        generatedCode: result.code, params, modes, selectedMode: modes.length ? modes[0].id : '',
        testInputs: inputs,
        testOutput: null, step: 3, isGenerating: false, generationAbort: null,
        debugRounds: [], debugStream: '',
      })
    } catch (e) {
      if (abort.signal.aborted) {
        // 中止时代码不完整，留在核验页无意义——退回文档步骤继续编辑
        set({ isGenerating: false, generationAbort: null, step: 2 })
        return
      }
      set({ error: String(e), isGenerating: false, generationAbort: null })
    }
  },

  runTest: async (files?: File[]) => {
    const { generatedMd, generatedCode, testInputs, selectedMode, editingToolId } = get()
    if (!generatedCode.trim()) return
    const controller = new AbortController()
    set({ isTesting: true, testAbortController: controller, error: null, testOutput: null })
    try {
      // 多模式：把选中的 mode 合并进测试参数
      const inputs = selectedMode ? { ...testInputs, mode: selectedMode } : testInputs
      const result = await toolApi.testWithInput(generatedMd, generatedCode, inputs, files, controller.signal, editingToolId)
      set({ testOutput: result, isTesting: false, testAbortController: null })
    } catch (e) {
      if ((e as Error).name === 'AbortError') {
        set({ isTesting: false, testAbortController: null })
      } else {
        set({ error: String(e), isTesting: false, testAbortController: null })
      }
    }
  },

  stopTest: () => {
    const { testAbortController } = get()
    if (testAbortController) testAbortController.abort()
    set({ isTesting: false, testAbortController: null })
  },

  autoDebug: async (files?: File[]) => {
    const { generatedMd, generatedCode, testInputs, selectedMode, editingToolId } = get()
    if (!generatedCode.trim()) return
    if (singleTestOnly(editingToolId, get().governance, get().baselineGovernance)) {
      set({ error: '请先保存治理配置或使用单次测试' })
      return
    }

    const controller = new AbortController()
    set({ isAutoDebugging: true, abortController: controller, error: null, debugRounds: [], debugStream: '' })

    try {
      // 多模式：把选中的 mode 合并进测试参数
      const inputs = selectedMode ? { ...testInputs, mode: selectedMode } : testInputs
      await toolApi.autoDebug(generatedMd, generatedCode, inputs, files, (eventType, data) => {
        switch (eventType) {
          case 'debug_start':
            set({ debugStream: `🚀 自动调试启动 (最多 ${data.max_rounds} 轮)\n` })
            break
          case 'round_start':
            set((s) => ({ debugRounds: [...s.debugRounds, { round: Number(data.round), stdout: '', stderr: '', success: false, analysis: '' }] }))
            break
          case 'exec_result':
            set((s) => {
              const rounds = [...s.debugRounds]
              const last = rounds[rounds.length - 1]
              if (last) { last.stdout = String(data.stdout || ''); last.stderr = String(data.stderr || ''); last.success = Boolean(data.success) }
              return { debugRounds: rounds, testOutput: { stdout: String(data.stdout || ''), stderr: String(data.stderr || ''), exit_code: 0, success: Boolean(data.success) } }
            })
            break
          case 'thinking':
            set((s) => {
              const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]
              if (last) {
                const msg = (data.message as string) || ''
                if (msg.includes('过短') || msg.includes('跳过')) {
                  // 分析结果提示：追加，不覆盖已累积的 LLM 分析内容
                  last.analysis = last.analysis ? `${last.analysis}\n[WARN] ${msg}` : `[WARN] ${msg}`
                } else if (!last.analysis) {
                  // 首次开始分析
                  last.analysis = 'LLM 分析中...'
                }
              }
              return { debugRounds: rounds }
            })
            break
          case 'thinking_stream':
            set((s) => {
              const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]
              if (last) {
                // 第一个 token 到来时，清除"LLM 分析中..."占位符
                if (last.analysis === 'LLM 分析中...' || last.analysis.startsWith('LLM 分析中')) {
                  last.analysis = ''
                }
                last.analysis += (data.token || '')
              }
              return { debugRounds: rounds }
            })
            break
          case 'analysis_result':
            set((s) => {
              const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]
              if (last) {
                // 直接以分析结论替换占位符（LLM 分析的结论 + 修改计划）
                last.analysis = (data.analysis as string) || ''
              }
              return { debugRounds: rounds }
            })
            break
          case 'llm_error':
            set((s) => {
              const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]
              if (last) {
                const msg = (data.message as string) || 'LLM 调用异常'
                last.analysis = last.analysis && last.analysis !== 'LLM 分析中...'
                  ? `${last.analysis}\n❌ ${msg}`
                  : `❌ ${msg}`
              }
              return { debugRounds: rounds }
            })
            break
          case 'deps_start':
            set((s) => ({
              debugStream: s.debugStream + `\n📦 检测到依赖: ${(data.deps as string[]).join(', ')} (${data.env})\n`,
            }))
            break
          case 'dep_installing':
            set((s) => ({
              debugStream: s.debugStream + `\n⏳ 安装 ${data.dep} (${data.env})...\n`,
            }))
            break
          case 'pip_output':
            set((s) => ({
              debugStream: s.debugStream + `  ${data.line}\n`,
            }))
            break
          case 'pip_fallback':
            set((s) => ({
              debugStream: s.debugStream + `♻️ ${data.reason || '回退重试'}\n`,
            }))
            break
          case 'pip_analyzing':
            set((s) => ({
              debugStream: s.debugStream + `🤔 安装失败，LLM 分析原因中... (第${data.attempt}次重试)\n`,
            }))
            break
          case 'pip_analysis':
            set((s) => ({
              debugStream: s.debugStream + `[TIP] ${(data.analysis as Record<string,string>)?.reason || '未知'}: ${(data.analysis as Record<string,string>)?.suggestion || ''}\n`,
            }))
            break
          case 'dep_already':
            set((s) => ({
              debugStream: s.debugStream + `[OK] ${data.dep} 已安装，跳过 (${data.env})\n`,
            }))
            break
          case 'dep_installed':
            set((s) => ({
              debugStream: s.debugStream + `[OK] ${data.dep} 安装完成 (${data.env})\n`,
            }))
            break
          case 'dep_failed':
            set((s) => ({
              debugStream: s.debugStream + `❌ ${data.dep} 安装失败: ${data.reason || ''}\n`,
            }))
            break
          case 'env_switch':
            set((s) => ({
              debugStream: s.debugStream + `[WARN] 全局安装 ${data.dep} 失败，切换到本地环境\n`,
            }))
            break
          case 'deps_done':
            set((s) => ({
              debugStream: s.debugStream + `[OK] 依赖安装完成\n`,
            }))
            break
          case 'missing_dep':
            set((s) => {
              const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]
              if (last) last.analysis = `安装依赖: ${data.module}`
              return { debugRounds: rounds, debugStream: s.debugStream + `📦 安装缺失依赖: ${data.module}\n` }
            })
            break
          case 'dep_installed':
            set((s) => {
              const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]
              if (last) last.analysis = `依赖已安装: ${data.module}`
              return { debugRounds: rounds, debugStream: s.debugStream + `[OK] 依赖已安装: ${data.module}\n` }
            })
            break
          case 'code_updated':
            set({ generatedCode: String(data.code || '') })
            set((s) => { const rounds = [...s.debugRounds]; const last = rounds[rounds.length - 1]; if (last) last.code = String(data.code || ''); return { debugRounds: rounds } })
            break
          case 'done':
          case 'stopped':
            if (data.code) set({ generatedCode: String(data.code) })
            set({ isAutoDebugging: false, abortController: null })
            break
        }
      }, controller.signal, editingToolId)
    } catch (e) {
      // 异常退出时也调用 stop 端点，确保后台停止
      if ((e as Error).name === 'AbortError') {
        set({ isAutoDebugging: false, abortController: null })
      } else {
        set({ error: String(e), isAutoDebugging: false, abortController: null })
      }
      // 调用后端 stop 端点确保后台也停止
      if (editingToolId || generatedMd) {
        toolApi.stopAutoDebug(generatedMd, editingToolId).catch(() => {})
      }
    }
  },

  stopAutoDebug: () => {
    const { abortController, generatedMd, editingToolId } = get()
    if (abortController) abortController.abort()
    // 同时调用后端 stop 端点（即使 SSE 连接已断开也能可靠停止）
    if (editingToolId || generatedMd) {
      toolApi.stopAutoDebug(generatedMd, editingToolId).catch(() => {})
    }
    set({ isAutoDebugging: false, abortController: null })
  },

  registerTool: async () => {
    const { generatedMd, generatedCode, testInputs, referenceCode, tags } = get()
    if (!generatedMd.trim()) return
    set({ isGenerating: true, error: null })
    try {
      if (get().governanceError) throw new Error(get().governanceError)
      const result = await toolApi.register(generatedMd, generatedCode, testInputs, get().description, referenceCode, tags, get().governance)
      set({ registeredId: result.tool_id, step: 4, isGenerating: false })
      // 刷新资源列表
      useResourceStore.getState().fetchToolsFromApi()
      // 自动加入工具空间
      const { useWorkspaceToolStore } = await import('@/stores/workspace-tool-store')
      const toolName = generatedMd.match(/^#\s*(.+)$/m)?.[1] || result.tool_id
      useWorkspaceToolStore.getState().addTool({
        id: result.tool_id,
        name: toolName,
        tags: tags,
        loadedAt: new Date().toISOString(),
      })
    } catch (e) { set({ error: String(e), isGenerating: false }) }
  },
}))
