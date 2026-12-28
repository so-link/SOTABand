import { create } from 'zustand'
import type { Message, FileAttachment, InlineCard } from '@/types/chat'
import { MockChatService } from '@/services/mock/chat'
import { ApiChatService, confirmPlatformCall, cancelPlatformCall, notifyAgentPendingCancelled } from '@/services/api/chat'

// 开发模式下可通过 VITE_USE_MOCK 切换回 mock 服务
const useMock = import.meta.env.VITE_USE_MOCK === 'true'
const chatService = useMock ? new MockChatService() : new ApiChatService()

/** 引用：平台文件（f_<id>）或数据集（dataset:<id>[/<rel>]）。
 *  文件引用（含数据集内文件 dataset:<id>/<rel>）发送时带内容预览；
 *  数据集目录引用只带 id，由 LLM 用 list_datasets/get_dataset_info 查到
 *  并传给工具。 */
export interface PathRef {
  name: string
  /** 引用凭证：f_<12hex>、dataset:<id>（目录）或 dataset:<id>/<rel>（数据集内文件） */
  fileId: string
  /** 'dataset' 仅表示数据集目录引用；数据集内文件按文件附件发送 */
  kind: 'file' | 'dataset'
}

interface ChatState {
  messages: Message[]
  isSending: boolean
  attachedFiles: FileAttachment[]
  inputText: string
  /** 当前会话 ID：新会话创建时生成唯一 ID，切换历史会话时替换 */
  sessionId: string
  /** 会话列表/标题变更计数，右侧「对话历史」据此刷新 */
  sessionsVersion: number
  /** 首屏初始化完成：历史记录加载（成功/失败/跳过）结束后置 true。
      用于 ChatEmptyState 判断是否可以渲染最终内容，避免资源+历史加载期间的闪刷。 */
  initialized: boolean
  /** 拖拽进来的文件/目录路径引用（@文件名 → 完整路径） */
  pathRefs: PathRef[]
  /** 平台操作确认策略：手工（每张确认卡都要用户点）/ 自动（收到即执行） */
  confirmPolicy: 'manual' | 'auto'
  setConfirmPolicy: (p: 'manual' | 'auto') => void

  setInputText: (text: string) => void
  addAttachment: (file: FileAttachment) => void
  removeAttachment: (id: string) => void
  addPathRef: (ref: PathRef) => void
  removePathRef: (name: string) => void
  pruneAttachmentsToValidIds: (validIds: Set<string>) => void
  sendMessage: (opts?: { content: string; attachments: FileAttachment[] }) => Promise<void>
  sendDirectMessage: (content: string, origin?: { messageId?: string; cardId: string }) => Promise<void>
  /** 隐藏轮次：把平台操作回执交给助手解读，生成一条新的助手气泡 */
  explainPlatformReceipt: (receipt: Record<string, unknown>) => Promise<void>
  stopMessage: () => void
  addMessage: (msg: Message) => void
  clearMessages: () => void
  /** 登出/换人：清空对话、待发附件与输入框，开一个新会话 */
  resetForUserSwitch: () => void
  loadMessagesFromApi: () => Promise<void>
  /** 加载指定历史会话的消息并切换为当前会话 */
  switchSession: (sessionId: string) => Promise<void>
  /** 删除一个历史会话 */
  deleteSession: (sessionId: string) => Promise<void>
  /** 平台确认卡：确认/取消待执行操作，结果卡追加到同一消息 */
  resolvePlatformOp: (messageId: string, cardId: string, action: 'confirm' | 'cancel') => Promise<void>
  /** 工作空间工具执行确认卡（workspace-exec）：幂等确认/取消（同步占位 + op_id 去重，auto/手点不重复） */
  resolveWorkspaceExecOp: (messageId: string, cardId: string, action: 'confirm' | 'cancel') => Promise<void>
  /** 工具选择/执行确认卡：点选后回写 selected 标记，按钮即刻失效防止重复选择 */
  markCardSelected: (messageId: string, cardId: string, label: string) => void
  /** 长任务终态：写进 task-progress 卡 data，由 markExecCardStatus 统一回灌确认卡 */
  setTaskTerminal: (cardId: string, status: 'completed' | 'failed' | 'cancelled') => void
}

/** 生成会话唯一 ID（浏览器无 crypto.randomUUID 时退化为时间戳 + 随机数） */
function newSessionId(): string {
  try {
    if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID()
  } catch { /* ignore */ }
  return `sess-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

let nextId = 1
function genId(): string {
  return `msg-${Date.now()}-${nextId++}`
}

/** 从消息文本里恢复数据集引用（dataset:<id> 拼在文本里，历史回放时补成 chip）。
 *  字符类不能只写 ASCII：数据集 id 可以是中文（如「奶昔预测模型测试数据_…」）。 */
function restoreDatasetRefs(content: string): Message['attachments'] {
  const ids = (content || '').match(/dataset:[^\s，。；;、)）】」》"']+/g) || []
  return ids.map((fid) => ({
    id: fid,
    fileName: fid.replace('dataset:', ''),
    filePath: '',
    fileSize: 0,
    format: '',
    fileId: fid,
  }))
}

/**
 * 执行确认卡终态同步：确认卡所在轮次与工具执行轮次天然分开（确认卡下发后
 * 本轮即结束，执行发生在确认之后的新消息里），因此**不能**把结果搬到确认卡
 * 上——那会让执行结果出现在用户选择之前，且选择卡本身被改写得看不见了。
 *
 * 这里只按 target_card_id 给确认卡打终态徽标（已执行/执行失败），结果数据留在
 * 结果卡原位展示（时序正确：确认卡 → 用户选择 → 结果卡 → 助手分析）。
 */
function markExecCardStatus(messages: Message[]): Message[] {
  const statusByTarget = new Map<string, 'executed' | 'failed'>()
  for (const m of messages) {
    for (const c of m.cards || []) {
      const d = c.data as Record<string, unknown>
      // 任何带 target_card_id 的卡都是确认卡的回灌目标，不能按 type 白名单过滤：
      // card_type 由工具自报（agent.py 透传 tool_result.card_type），dataset-summary /
      // evaluation-result 这类类型同样带 target_card_id，被白名单跳过就永远停在
      // 「待确认」，而执行其实早已发生。任务卡（task-progress）也在这条路径上。
      if (!d?.target_card_id) continue
      const target = String(d.target_card_id)
      const res = (d.result as Record<string, unknown>) || null
      const hasError = d.error !== undefined && d.error !== null && d.error !== ''
      // 长任务终态由 TaskProgressCard 轮询后写进 data.taskTerminal：任务提交成功
      // 不等于执行成功，失败/取消时确认卡不能停在「已执行」。failed 只升级不降级，
      // 同一 target 上后到的结果卡不能把 failed 冲回 executed。
      const terminal = d.taskTerminal
      const st: 'executed' | 'failed' =
        (terminal === 'failed' || terminal === 'cancelled' || hasError ||
          (!!res && typeof res.status === 'string' && res.status !== 'success'))
          ? 'failed' : 'executed'
      if (st === 'failed' || !statusByTarget.has(target)) statusByTarget.set(target, st)
    }
  }
  if (statusByTarget.size === 0) return messages
  let changed = false
  const out = messages.map((m) => {
    if (!m.cards?.some((c) => statusByTarget.has(c.id))) return m
    let touched = false
    const cards = m.cards.map((c) => {
      const st = statusByTarget.get(c.id)
      // 值没变就返回原卡：流式 chunk 每次都会重算，重建对象会让整列卡片重渲染。
      if (!st || c.type !== 'tool-confirm' || c.data.exec_status === st) return c
      touched = true
      return { ...c, data: { ...c.data, exec_status: st } }
    })
    if (!touched) return m
    changed = true
    return { ...m, cards }
  })
  return changed ? out : messages
}

/**
 * 卡片 `_action` 钩子：平台操作成功后自动刷新对应空间。
 * （定时任务视图 CronJobsView 挂载时自动 reload，无需在此刷新。）
 */
async function refreshSpacesForAction(action: unknown): Promise<void> {
  if (typeof action !== 'string' || !action) return
  try {
    const { useResourceStore } = await import('@/stores/resource-store')
    const rs = useResourceStore.getState()
    switch (action) {
      case 'register_dataset':
        await rs.fetchDatasetsFromApi()
        break
      case 'register_model':
        await rs.fetchModelsFromApi()
        break
      case 'create_tool':
      case 'modify_tool':
      case 'register_tool':
        await rs.fetchToolsFromApi()
        break
      case 'create_agent':
      case 'register_agent':
      case 'start_agent':
      case 'stop_agent':
        await rs.fetchAgentsFromApi()
        break
    }
  } catch { /* 刷新失败不影响对话 */ }
}

/**
 * 从历史恢复后回放平台操作终态：落库的确认卡是下发时的 pending 快照，
 * 确认/执行发生在前端内存里，刷新后会「退回待确认」。用审计流水（按
 * owner+session 过滤）把 op 的最终状态写回卡片 data，并为已执行/失败的
 * 操作补上结果卡，使历史视图与执行时一致。
 */
async function replayPlatformCards(sessionId: string): Promise<void> {
  try {
    const { fetchPlatformOps } = await import('@/services/api/chat')
    const ops = await fetchPlatformOps(sessionId)
    if (ops.length === 0) return
    // op_id → 最终审计行（后端按时间倒序返回，首次出现即最新）
    const finalByOp = new Map<string, (typeof ops)[number]>()
    for (const o of ops) {
      if (o.op_id && !finalByOp.has(o.op_id)) finalByOp.set(o.op_id, o)
    }
    const stateOf = (status: string): string | null => {
      if (status === 'executed') return 'confirmed'
      if (status === 'failed') return 'failed'
      if (status === 'cancelled') return 'cancelled'
      if (status === 'superseded') return 'superseded'
      // pending / confirmed / confirm_rejected 等中间态与异常态不改卡片：
      // 是否过期由卡片按 expires_at 自行判定，避免误标成"未执行成功"
      return null
    }
    let changedAny = false
    const before = useChatStore.getState().messages
    const patched = before.map((m) => {
      if (!m.cards?.length) return m
      let cards = m.cards
      let changed = false
      // ① 确认卡回放到终态
      cards = cards.map((c) => {
        if (c.type !== 'platform-confirm') return c
        const opId = String((c.data as Record<string, unknown>)?.op_id || '')
        const row = opId ? finalByOp.get(opId) : undefined
        const st = row ? stateOf(row.status) : null
        if (!st) return c
        changed = true
        return { ...c, data: { ...c.data, status: st, submitting: undefined } }
      })
      // ② 已执行/失败但缺结果卡（结果卡只在内存中追加过）→ 按审计补上
      for (const c of cards) {
        if (c.type !== 'platform-confirm') continue
        const d = c.data as Record<string, unknown>
        const opId = String(d.op_id || '')
        const row = opId ? finalByOp.get(opId) : undefined
        if (!row || !['executed', 'failed'].includes(row.status)) continue
        if (cards.some((x) => x.type === 'platform-result'
          && String((x.data as Record<string, unknown>)?.op_id || '') === opId)) continue
        let result: unknown
        try { result = row.result_json ? JSON.parse(row.result_json) : undefined } catch { result = undefined }
        cards = [...cards, {
          id: `card-replay-${opId}`,
          type: 'platform-result' as const,
          title: row.status === 'executed' ? '平台操作已执行' : '平台操作未执行',
          summary: String(d.summary || ''),
          data: {
            op_id: opId,
            tool: row.tool,
            status: row.status === 'executed' ? 'ok' : 'error',
            result,
            error: row.error || undefined,
          },
        }]
        changed = true
      }
      return changed ? { ...m, cards } : m
    })
    changedAny = patched.some((m, i) => m !== before[i])
    // 回放请求期间用户可能已切走会话，此时不能再覆盖新会话的消息
    if (changedAny && useChatStore.getState().sessionId === sessionId) {
      useChatStore.setState({ messages: patched })
    }
  } catch { /* 回放失败保持快照展示 */ }
}

// 流式忙线尾段（如首轮 done 后标题总结期间 isSending 仍为 true）收到的选择卡/程序直发消息暂存队列。
// 用户主动停止或切换/新建/删除会话时递增 stopEpoch 并清空队列，旧纪元项永久作废。
let stopEpoch = 0
type RollbackSet = (fn: (s: ChatState) => Partial<ChatState>) => void

function rollbackUnsentSelected(set: RollbackSet | undefined, keys: Set<string>): void {
  // 只回滚「尚未发出就被取消」的暂存卡片：已出队发出的项不在待清队列中，不会误回滚。
  if (!set || keys.size === 0) return
  set((s) => ({
    messages: s.messages.map((m) => {
      if (!m.cards?.some((c) => keys.has(`${m.id}::${c.id}`))) return m
      let changed = false
      const cards = m.cards.map((c) => {
        if (!keys.has(`${m.id}::${c.id}`) || typeof c.data.selected !== 'string') return c
        changed = true
        const nextData = { ...c.data }
        delete nextData.selected
        delete nextData.confirmAction
        return { ...c, data: nextData }
      })
      return changed ? { ...m, cards } : m
    }),
  }))
}

const deferredDirectSends: Array<{
  sessionId: string
  content: string
  epoch: number
  origin?: { messageId?: string; cardId: string }
}> = []

function clearDeferredDirectSends(set?: RollbackSet): void {
  const keys = new Set(
    deferredDirectSends
      .map((it) => it.origin)
      .filter((o): o is { messageId: string; cardId: string } => Boolean(o && o.messageId && o.cardId))
      .map((o) => `${o.messageId}::${o.cardId}`),
  )
  deferredDirectSends.length = 0
  rollbackUnsentSelected(set, keys)
}

// workspace-exec 确认/取消走独立幂等命令队列（不混入通用文本队列，绝不把确认话术当新需求补发）。
const handledWorkspaceOps = new Set<string>()
const pendingWorkspaceOps: Array<{
  sessionId: string
  epoch: number
  opKey: string
  text: string
  messageId: string
  cardId: string
}> = []

function clearPendingWorkspaceOps(set?: RollbackSet): void {
  const items = pendingWorkspaceOps.splice(0, pendingWorkspaceOps.length)
  for (const it of items) handledWorkspaceOps.delete(it.opKey)
  rollbackUnsentSelected(set, new Set(items.map((it) => `${it.messageId}::${it.cardId}`)))
}

function cancelPendingTurnQueues(set?: RollbackSet): void {
  clearDeferredDirectSends(set)
  clearPendingWorkspaceOps(set)
}

function flushDeferredDirectSends(get: () => ChatState): void {
  if (get().isSending || deferredDirectSends.length === 0) return
  const batch = deferredDirectSends.splice(0, deferredDirectSends.length)
  for (const item of batch) {
    // 只补发当前纪元且仍属于当前会话的消息；首条发送同步把 isSending 置 true，其余项自动回队串行补发。
    if (item.epoch === stopEpoch && item.sessionId === get().sessionId) {
      void get().sendDirectMessage(item.content, item.origin)
    }
  }
}

function flushPendingWorkspaceOps(get: () => ChatState): void {
  if (get().isSending || pendingWorkspaceOps.length === 0) return
  const batch = pendingWorkspaceOps.splice(0, pendingWorkspaceOps.length)
  const deferredBack: typeof batch = []
  for (const item of batch) {
    if (item.epoch !== stopEpoch || item.sessionId !== get().sessionId) continue
    if (get().isSending) {
      deferredBack.push(item)
      continue
    }
    void get().sendMessage({ content: item.text, attachments: [] })
  }
  if (deferredBack.length > 0) pendingWorkspaceOps.unshift(...deferredBack)
}

export const useChatStore = create<ChatState>((set, get) => ({
  messages: [],
  isSending: false,
  attachedFiles: [],
  inputText: '',
  sessionId: newSessionId(),
  sessionsVersion: 0,
  initialized: false,
  pathRefs: [],
  // 确认策略：默认手工，用户可切换并持久化到 localStorage
  confirmPolicy: (typeof localStorage !== 'undefined' &&
    (localStorage.getItem('sota.platform_confirm_policy') === 'auto' ? 'auto' : 'manual')) as 'manual' | 'auto',
  setConfirmPolicy: (p) => {
    try { localStorage.setItem('sota.platform_confirm_policy', p) } catch { /* ignore */ }
    set({ confirmPolicy: p })
  },

  setInputText: (text) => set({ inputText: text }),

  // 同一个文件重复附加没有意义（拖拽可能连拖两次，双击也可能手抖），按 id 去重。
  // 注意：必须返回对象而非裸数组，zustand 会把返回值 Object.assign 进 state，
  // 返回数组会让下标变成 state 的键，直接污染整个 store。
  addAttachment: (file) =>
    set((s) =>
      s.attachedFiles.some((f) => f.id === file.id)
        ? { attachedFiles: s.attachedFiles }
        : { attachedFiles: [...s.attachedFiles, file] },
    ),

  removeAttachment: (id) =>
    set((s) => ({ attachedFiles: s.attachedFiles.filter((f) => f.id !== id) })),

  addPathRef: (ref) =>
    set((s) => ({ pathRefs: [...s.pathRefs, ref] })),

  removePathRef: (name) =>
    set((s) => ({
      pathRefs: s.pathRefs.filter((r) => r.name !== name),
    })),

  // 「我的文件」是文件的唯一来源：文件被删掉后，输入框里待发的附件和
  // 历史消息上的附件标签都会变成指向不存在路径的悬空引用，
  // 继续发给后端只会让工具执行时找不到文件。故由「我的文件」在变动后
  // 传入"仍然有效的文件 id 集合"，一次性清掉失效引用。
  // （清空「我的文件」即传空集合；将来若支持删除单个文件，传剩余集合即可复用。）
  pruneAttachmentsToValidIds: (validIds) =>
    set((s) => {
      const attachedFiles = s.attachedFiles.filter((f) => validIds.has(f.id))
      let changed = attachedFiles.length !== s.attachedFiles.length

      const messages = s.messages.map((m) => {
        if (!m.attachments || m.attachments.length === 0) return m
        const kept = m.attachments.filter((f) => validIds.has(f.id))
        if (kept.length === m.attachments.length) return m
        changed = true
        // 全部失效时置为 undefined 而非空数组，避免气泡渲染出空的附件区
        return { ...m, attachments: kept.length > 0 ? kept : undefined }
      })

      // 返回原 state 表示无变化：zustand 内部用 Object.is 比较，
      // 引用相同则跳过通知，避免消息列表无谓重渲染。
      if (!changed) return s
      return { attachedFiles, messages }
    }),

  addMessage: (msg) =>
    set((s) => ({ messages: [...s.messages, msg] })),

  // 清空对话 = 开一个新会话（旧会话保留在「对话历史」里，可随时点回来继续）
  clearMessages: () => {
    // 作废旧流收尾与队列（纪元递增），并同步复位忙态（不变量：递增 stopEpoch 处必须复位 isSending）
    stopEpoch += 1
    cancelPendingTurnQueues(set)
    set((s) => ({
      messages: [],
      sessionId: newSessionId(),
      isSending: false,
      sessionsVersion: s.sessionsVersion + 1,
      // 新会话的 empty-state 指引不依赖历史加载：不置 true 会一直停在
      // 「加载中」占位（加载副作用只在首屏跑一次，不会再触发）。
      initialized: true,
    }))
  },

  // 登出/换人：上一个账号的对话与输入草稿一律丢弃
  resetForUserSwitch: () => {
    stopEpoch += 1
    cancelPendingTurnQueues(set)
    handledWorkspaceOps.clear()
    set((s) => ({
      messages: [],
      attachedFiles: [],
      pathRefs: [],
      inputText: '',
      isSending: false,
      sessionId: newSessionId(),
      sessionsVersion: s.sessionsVersion + 1,
      initialized: false,
    }))
  },

  // 启动时从后端恢复最近一次会话（此前只存 localStorage，换浏览器即丢）
  loadMessagesFromApi: async () => {
    if (get().messages.length > 0) {
      set({ initialized: true })
      return
    }
    try {
      const res = await fetch('/api/chat/sessions?limit=1')
      if (!res.ok) return
      const data = await res.json()
      const latest = (data.sessions || [])[0]
      if (latest?.session_id) await get().switchSession(latest.session_id)
    } catch { /* 后端不可用时保持空对话 */ }
    finally {
      set({ initialized: true })
    }
  },

  // 从消息文本里恢复数据集引用（dataset:<id> 拼在文本里，历史回放时补成 chip）
  // 点击「对话历史」中的会话：加载消息并把当前会话切过去，后续消息接在该会话上
  switchSession: async (sessionId) => {
    if (!sessionId) return
    // 在 await 拉取历史前作废旧流队列（回滚趁旧 messages 还在内存）并同步复位 isSending——
    // 必须同步复位：递增 stopEpoch 后旧流 finally 不再复位 isSending，若 fetch 失败才复位会永久卡在 true。
    stopEpoch += 1
    cancelPendingTurnQueues(set)
    set({ isSending: false })
    try {
      const res = await fetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`)
      if (!res.ok) return
      const data = await res.json()
      const restored: Message[] = (data.messages || []).map(
        (m: { id: number; role: string; content: string; cards?: unknown[]; attachments?: unknown[]; created_at: number }) => ({
          id: `db-${m.id}`,
          role: m.role === 'agent' ? 'agent' : 'user',
          content: m.content,
          timestamp: new Date(m.created_at * 1000).toISOString(),
          // 落库卡片是 {type, card_id?, title, summary, data} 原始事件形状：
          // 规范化成前端 InlineCard（稳定 id 优先取 card_id——执行卡/结果卡
          // 的回灌按它配对；旧数据无 card_id 则按消息+序号生成），否则
          // 历史卡片没有 id，重复选择禁用与结果回灌都会失效。
          cards: Array.isArray(m.cards) && m.cards.length > 0
            ? (m.cards as Array<Record<string, unknown>>).map((c, i) => ({
                id: (typeof c.card_id === 'string' && c.card_id) || `db-card-${m.id}-${i}`,
                type: c.type as InlineCard['type'],
                title: String(c.title || ''),
                summary: String(c.summary || ''),
                data: (c.data as Record<string, unknown>) || {},
              }))
            : undefined,
          // 历史回放：附件/引用一并恢复（刷新后仍能看到）
          attachments: Array.isArray(m.attachments) && m.attachments.length > 0
            ? m.attachments as Message['attachments']
            : restoreDatasetRefs(m.content),
        }),
      )
      // 落库的卡片是下发时的 pending 快照：用审计流水把已确认/已执行/已取消的
      // 操作回放成终态，并补上缺失的执行结果卡，刷新后不再看到假「待确认」。
      // isSending 已在切换开始时同步复位；此处不再强写，避免拉取期间用户新发起一轮被误清忙态
      set({ messages: markExecCardStatus(restored), sessionId })
      void replayPlatformCards(sessionId)
    } catch { /* ignore */ }
  },

  // 删除历史会话；若删的是当前会话，则回到新会话
  deleteSession: async (sessionId) => {
    const isCurrent = get().sessionId === sessionId
    if (isCurrent) {
      stopEpoch += 1
      cancelPendingTurnQueues(set)
    }
    try {
      await fetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' })
    } catch { /* ignore */ }
    set((s) => ({
      sessionsVersion: s.sessionsVersion + 1,
      ...(s.sessionId === sessionId
        ? { messages: [], sessionId: newSessionId(), ...(isCurrent ? { isSending: false } : {}) }
        : {}),
    }))
  },

  stopMessage: () => {
    // 先作废本轮暂存队列（并回滚尚未发出的本地 selected 标记）并递增停止纪元，再 abort / 后端 stop。
    stopEpoch += 1
    cancelPendingTurnQueues(set)
    chatService.stopChat().catch(() => {})
    set({ isSending: false })
  },

  // 平台确认卡的确认/取消：直连网关端点（不经 LLM），网关回执以结果卡呈现。
  resolvePlatformOp: async (messageId, cardId, action) => {
    const msg = get().messages.find((m) => m.id === messageId)
    const card = msg?.cards?.find((c) => c.id === cardId)
    if (!msg || !card || card.type !== 'platform-confirm') return
    const d = card.data
    // 重复点击/终态忽略（网关侧也有幂等与状态机兜底）
    if (d.submitting || (typeof d.status === 'string' && d.status !== 'pending')) return
    const opId = String(d.op_id || '')
    if (!opId) return

    const patchCard = (patch: Record<string, unknown>) =>
      set((s) => ({
        messages: s.messages.map((m) =>
          m.id !== messageId
            ? m
            : {
                ...m,
                cards: m.cards?.map((c) =>
                  c.id === cardId ? { ...c, data: { ...c.data, ...patch } } : c,
                ),
              },
        ),
      }))
    const appendCard = (newCard: InlineCard) =>
      set((s) => ({
        messages: s.messages.map((m) =>
          m.id !== messageId ? m : { ...m, cards: [...(m.cards || []), newCard] },
        ),
      }))

    patchCard({ submitting: action, error: undefined })

    const receipt =
      action === 'confirm'
        ? await confirmPlatformCall({
            opId,
            token: String(d.token || ''),
            fingerprint: String(d.fingerprint || ''),
            sessionId: get().sessionId,
          })
        : await cancelPlatformCall({ opId, sessionId: get().sessionId })

    if (action === 'cancel') {
      // 取消失败（已过期/已确认等）：原因直接展示在确认卡上
      patchCard(
        receipt.status === 'ok'
          ? { submitting: undefined, status: 'cancelled' }
          : { submitting: undefined, error: receipt.error || '取消失败' },
      )
      // start_agent 卡片取消成功后，静默通知子进程清掉对应 _pending_agents 内存待办
      // （网关 op 已取消、前端无气泡、后端不调 LLM），与文字取消形成双向闭环且不碰正向确认续跑。
      if (receipt.status === 'ok' && String(d.tool || '') === 'start_agent') {
        await notifyAgentPendingCancelled({ sessionId: get().sessionId, opId: opId })
      }
      return
    }

    // confirm：成功/失败都追加结果卡（结果只认网关回执）
    const ok = receipt.status === 'ok' || receipt.status === 'executed'
    const tool = String(receipt.tool || d.tool || '')
    const errText = receipt.error || ''
    patchCard({
      submitting: undefined,
      // 若确认前该 op 已在别处被取消（网关拒绝），卡片如实显示已取消而非执行失败
      status: ok ? 'confirmed' : (errText.includes('cancelled') ? 'cancelled' : 'failed'),
      error: ok ? undefined : errText || '执行失败',
    })
    appendCard({
      id: `card-${Date.now()}-platform-result`,
      type: 'platform-result',
      title: ok ? '平台操作已执行' : '平台操作未执行',
      summary: String(d.summary || ''),
      data: {
        op_id: opId,
        tool,
        status: ok ? 'ok' : 'error',
        result: receipt.result,
        error: receipt.error,
        // 工具名即动作名（register_dataset/create_tool/...），驱动空间自动刷新
        _action: ok ? tool : undefined,
      },
    })
    if (ok) await refreshSpacesForAction(tool)
    // start_agent 确认成功 → 自动续跑原请求。
    // 后端 _dispatch_to_agent 遇到「Agent 未运行」只发起启动，并把原请求
    // 存进 _pending_agents 后 return；启动经确认卡异步完成，若没人再触发
    // 一轮对话，用户的原始提问（如「广州明天天气怎么样？」）就被丢弃。
    // 这里补发原话（confirm_data.request 由后端随卡下发），让后端把待办
    // 请求重投给刚启动的 Agent。
    // 仅 start_agent 续跑：手工确认时用户点了「确认执行」，自动确认时卡片
    // 由策略直接执行，两种路径都要把原请求接着交给刚启动的 Agent，用户不必
    // 重新描述。续跑必须排在下面的回执解读之前——解读会置 isSending，一旦
    // 它先跑，续跑会被忙线拦掉；反过来续跑忙线时解读自行跳过。
    if (ok && tool === 'start_agent') {
      const original = String(d.request || '').trim()
      if (original) void get().sendDirectMessage(original)
    }
    // 把网关回执交回助手，用自然语言解读进对话（隐藏轮次）。
    // 助手繁忙（含上面的自动续跑）时跳过——结果卡本身已完整展示。
    void get().explainPlatformReceipt({
      tool,
      status: ok ? 'ok' : 'error',
      summary: String(d.summary || ''),
      result: receipt.result,
      error: receipt.error,
    })
  },

  resolveWorkspaceExecOp: async (messageId, cardId, action) => {
    const s0 = get()
    const msg = s0.messages.find((m) => m.id === messageId)
    const card = msg?.cards?.find((c) => c.id === cardId)
    if (!card || card.type !== 'tool-confirm' || card.data?.kind !== 'workspace-exec') return
    const d = card.data
    const sid = s0.sessionId
    const opKey = `${sid}:${String(d.op_id || cardId)}`
    if (handledWorkspaceOps.has(opKey)) return
    // 幂等守卫与 resolvePlatformOp 同构：同步占位后，连点、auto+手点、重试重发同 op_id 卡都只会执行一次。
    if (d.submitting || d.selected || d.exec_status) return

    handledWorkspaceOps.add(opKey)
    if (handledWorkspaceOps.size > 2000) {
      const oldest = handledWorkspaceOps.values().next().value
      if (oldest && oldest !== opKey) handledWorkspaceOps.delete(oldest)
    }
    const label = action === 'confirm' ? '已确认执行' : '已取消'
    set((s) => ({
      messages: s.messages.map((m) =>
        m.id !== messageId
          ? m
          : {
              ...m,
              cards: m.cards?.map((c) =>
                c.id === cardId
                  ? { ...c, data: { ...c.data, selected: label, confirmAction: action } }
                  : c
              ),
            }
      ),
    }))

    const text = action === 'confirm' ? '确认' : '取消'
    if (!get().isSending) {
      if (get().sessionId === sid) {
        await get().sendMessage({ content: text, attachments: [] })
      }
      return
    }
    pendingWorkspaceOps.push({ sessionId: sid, epoch: stopEpoch, opKey, text, messageId, cardId })
  },

  explainPlatformReceipt: async (receipt) => {
    // 平台确认卡执行成功后的隐藏轮次：不落 user 消息，仅生成助手解读气泡
    if (get().isSending) return
    const streamEpoch = stopEpoch
    set({ isSending: true })
    const agentMsgId = genId()
    set((s) => ({
      messages: [...s.messages, {
        id: agentMsgId, role: 'agent', content: '',
        timestamp: new Date().toISOString(),
      }],
    }))
    try {
      const stream = chatService.sendMessage({
        content: '（平台操作回执）', kind: 'platform_receipt', receipt,
        sessionId: get().sessionId,
      })
      for await (const chunk of stream) {
        set((s) => ({
          messages: s.messages.map((m) =>
            m.id === agentMsgId
              ? { ...m, content: chunk.content, cards: chunk.cards || m.cards, steps: chunk.steps || m.steps }
              : m
          ),
        }))
      }
    } catch { /* 解读失败不影响结果卡本身 */ }
    finally {
      if (stopEpoch === streamEpoch) {
        set((s) => ({ isSending: false, sessionsVersion: s.sessionsVersion + 1 }))
        flushDeferredDirectSends(get)
        flushPendingWorkspaceOps(get)
      } else {
        set((s) => ({ sessionsVersion: s.sessionsVersion + 1 }))
      }
    }
  },

  sendDirectMessage: async (content, origin) => {
    // 直接发送一条消息（不走输入框，也不携带/清空输入框里未发出的草稿文本与附件）。
    // 忙线期间暂存并按 (sessionId, content) 去重，避免同需求（如加入工具空间 request）重复补发。
    const text = content.trim()
    if (!text) return
    if (get().isSending) {
      const sid = get().sessionId
      if (!deferredDirectSends.some((it) => it.sessionId === sid && it.content === text && it.epoch === stopEpoch)) {
        deferredDirectSends.push({ sessionId: sid, content: text, epoch: stopEpoch, origin })
      }
      return
    }
    await get().sendMessage({ content: text, attachments: [] })
  },

  markCardSelected: (messageId, cardId, label) => {
    set((s) => ({
      messages: s.messages.map((m) =>
        m.id !== messageId
          ? m
          : {
              ...m,
              cards: m.cards?.map((c) =>
                c.id === cardId ? { ...c, data: { ...c.data, selected: label } } : c,
              ),
            },
      ),
    }))
  },

  // 按 cardId 全局定位而非 messageId：Agent 详情页的卡片不传 messageId，
  // 且那些卡片不在 chat store 里，找不到时是安全的 no-op。
  setTaskTerminal: (cardId, status) => {
    if (!cardId) return
    set((s) => {
      let touched = false
      const patched = s.messages.map((m) => {
        if (!m.cards?.some((c) => c.id === cardId)) return m
        touched = true
        return {
          ...m,
          cards: m.cards.map((c) => c.id === cardId
            ? { ...c, data: { ...c.data, taskTerminal: status } } : c),
        }
      })
      if (!touched) return s
      // 同一次 set 里回灌确认卡：markExecCardStatus 会读刚写入的 taskTerminal，
      // 后续流式 chunk 重算时结论一致，不会把失败态冲回「已执行」。
      return { messages: markExecCardStatus(patched) }
    })
  },

  sendMessage: async (opts?: { content: string; attachments: FileAttachment[] }) => {
    const streamEpoch = stopEpoch
    const streamSessionId = get().sessionId
    let textWithDatasets: string
    let allAttachments: FileAttachment[]
    if (opts) {
      // 卡片动作/程序续跑：只发指定内容与给定附件，不读取也不清空输入框草稿
      textWithDatasets = opts.content.trim()
      allAttachments = opts.attachments
      if (!textWithDatasets && allAttachments.length === 0) return
      set({ isSending: true })
    } else {
      const { inputText, attachedFiles, pathRefs } = get()
      if (!inputText.trim() && attachedFiles.length === 0 && pathRefs.length === 0) return

      // 引用分两类：文件作为附件传（后端读内容进 prompt）；数据集引用只把
      // id 拼进消息文本，由 LLM 用平台工具查到（不传内容）。
      const finalText = inputText.trim()
      const fileRefs = pathRefs.filter((r) => r.kind !== 'dataset')
      const datasetRefs = pathRefs.filter((r) => r.kind === 'dataset')
      const datasetTokens = datasetRefs.map((r) => r.fileId).filter(Boolean)
      textWithDatasets = [finalText, ...datasetTokens].filter(Boolean).join(' ')
      // 附件只带 file_id：真实大小/格式由后端从登记表解析（前端不猜、不查）
      const fileAttachments: FileAttachment[] = fileRefs.map((r) => ({
        id: r.fileId,
        fileName: r.name,
        fileId: r.fileId,
        filePath: '',
        fileSize: 0,
        format: '',
      }))
      allAttachments = [...attachedFiles, ...fileAttachments]

      set({ isSending: true, inputText: '', attachedFiles: [], pathRefs: [] })
    }

    // 添加用户消息
    const userMsg: Message = {
      id: genId(),
      role: 'user',
      content: textWithDatasets,
      timestamp: new Date().toISOString(),
      attachments: allAttachments.length > 0 ? allAttachments : undefined,
    }
    set((s) => ({ messages: [...s.messages, userMsg] }))

    // 创建 Agent 占位消息（流式更新）
    const agentMsgId = genId()
    const agentMsg: Message = {
      id: agentMsgId,
      role: 'agent',
      content: '',
      timestamp: new Date().toISOString(),
    }
    set((s) => ({ messages: [...s.messages, agentMsg] }))

    // 自动确认队列：流式进行中 isSending=true，此时直接调 sendDirectMessage /
    // resolvePlatformOp 会被「忙线」拦掉——auto 模式因此形同虚设，确认卡一直
    // 停在原地。统一收集到队列，流结束（isSending 归位）后按序执行。
    // 声明在 try 之外：finally 也要访问它（try 内声明会触发 ReferenceError）。
    const autoConfirmQueue: Array<() => void> = []
    // chunk.cards 是累积数组（card 帧与 done 帧都会带上），按 card.id 去重防止同一张卡重复入队。
    const autoQueuedCardIds = new Set<string>()

    try {
      // 获取当前工具空间的工具 ID 列表
      let workspaceToolIds: string[] = []
      try {
        const { useWorkspaceToolStore } = await import('@/stores/workspace-tool-store')
        workspaceToolIds = useWorkspaceToolStore.getState().tools.map(t => t.id)
      } catch { /* ignore */ }
      const stream = chatService.sendMessage(
        { content: textWithDatasets, attachments: allAttachments, workspaceToolIds, sessionId: streamSessionId },
        {
          // 后端标题总结完成后立即推送：刷新「对话历史」即时显示新标题
          onTitle: () => set((s) => ({ sessionsVersion: s.sessionsVersion + 1 })),
          // 文字「取消」已在网关取消对应 pending 单后下发：实时把当前页旧确认卡标为已取消（隐藏按钮）
          onPlatformOpUpdate: (data) => {
            const opId = String(data?.op_id || '')
            if (!opId || data?.status !== 'cancelled') return
            set((s) => ({
              messages: s.messages.map((m) => {
                if (!m.cards?.some((c) =>
                  c.type === 'platform-confirm' && c.data?.op_id === opId && c.data?.status === 'pending')) {
                  return m
                }
                return {
                  ...m,
                  cards: m.cards.map((c) =>
                    c.type === 'platform-confirm' && c.data?.op_id === opId && c.data?.status === 'pending'
                      ? { ...c, data: { ...c.data, status: 'cancelled', submitting: undefined } }
                      : c
                  ),
                }
              }),
            }))
          },
        },
      )

      for await (const chunk of stream) {
        // 卡片 _action 钩子：平台操作成功后自动刷新对应空间
        if (chunk.cards) {
          for (const card of chunk.cards) {
            const cardData = card.data
            if (!cardData) continue
            if (cardData.registered_dataset_id) {
              refreshSpacesForAction('register_dataset')
              continue
            }
            refreshSpacesForAction(cardData._action)
            // 自动确认策略：工作空间工具执行确认卡走幂等 resolveWorkspaceExecOp（按 op_id 去重，确认词发送），
            // 不再发「我选择第1个工具」文本（确认门消费后再收到该文本会被后端当成新工具需求重匹配）。
            if (card.type === 'tool-confirm' &&
                cardData.kind === 'workspace-exec' &&
                get().confirmPolicy === 'auto') {
              if (!autoQueuedCardIds.has(card.id)) {
                autoQueuedCardIds.add(card.id)
                autoConfirmQueue.push(() => {
                  if (get().sessionId === streamSessionId) {
                    void get().resolveWorkspaceExecOp(agentMsgId, card.id, 'confirm')
                  }
                })
              }
              continue
            }
            // 自动确认策略：收到 platform-confirm 卡即直接执行，不再等用户点按钮（按 card.id 去重 + 会话绑定）
            if (card.type === 'platform-confirm' &&
                get().confirmPolicy === 'auto' &&
                cardData.status === 'pending' &&
                !autoQueuedCardIds.has(card.id)) {
              autoQueuedCardIds.add(card.id)
              const msgWithThisCard = get().messages.find(m =>
                m.id === agentMsgId && m.cards?.some(c => c.id === card.id))
              // 若当前 chunk 还没把 card 挂到 agentMsg 上（同一次 set 里），
              // 先保证卡片在消息上再 resolve——resolvePlatformOp 内部会再打
              // 一次 set 刷新结果卡
              if (!msgWithThisCard) {
                set((s) => ({
                  messages: s.messages.map((m) =>
                    m.id === agentMsgId
                      ? { ...m, cards: [...(m.cards || []), card] }
                      : m
                  ),
                }))
              }
              autoConfirmQueue.push(() => {
                if (get().sessionId === streamSessionId) {
                  void get().resolvePlatformOp(agentMsgId, card.id, 'confirm')
                }
              })
            }
          }
        }
        set((s) => ({
          messages: markExecCardStatus(s.messages.map((m) => {
            if (m.id !== agentMsgId) return m
            // done 帧回带的 cards 是后端原始快照，不含前端点击/轮询后写入的运行时字段
            // （taskTerminal / selected）。按 id 并回去：避免流尾快照把刚点选或刚终态的卡片冲掉。
            const cards = chunk.cards
              ? chunk.cards.map((c) => {
                  const prev = m.cards?.find((p) => p.id === c.id)?.data
                  const terminal = prev?.taskTerminal
                  const selected = prev?.selected
                  if (!terminal && !selected) return c
                  return {
                    ...c,
                    data: {
                      ...c.data,
                      ...(terminal ? { taskTerminal: terminal } : {}),
                      ...(selected ? { selected } : {}),
                    },
                  }
                })
              : m.cards
            return { ...m, content: chunk.content, cards, steps: chunk.steps || m.steps }
          })),
        }))
      }
    } catch (e) {
      if ((e as Error).name === 'AbortError') {
        // 用户主动停止，不显示错误
      } else {
        const errMsg = e instanceof Error ? e.message : String(e)
        set((s) => ({
          messages: s.messages.map((m) =>
            m.id === agentMsgId
              ? { ...m, content: `[WARN] ${errMsg || '响应失败，请重试。'}` }
              : m
          ),
        }))
      }
    } finally {
      // 仅本轮未被停止/切会话作废时才复位 isSending 并冲刷队列；否则只刷会话计数，
      // 防止旧流迟到 finally 把停止后新起一轮的 isSending 误清或把旧队列冲进新会话。
      if (stopEpoch === streamEpoch) {
        set((s) => ({ isSending: false, sessionsVersion: s.sessionsVersion + 1 }))
        for (const run of autoConfirmQueue) run()
        flushDeferredDirectSends(get)
        flushPendingWorkspaceOps(get)
      } else {
        set((s) => ({ sessionsVersion: s.sessionsVersion + 1 }))
      }
      // 标题由后端 LLM 异步总结，稍后再刷一次会话列表让标题显示出来
      setTimeout(() => set((s) => ({ sessionsVersion: s.sessionsVersion + 1 })), 3000)
      // 刷新任务历史与最近使用（后端在 done 事件前已写入 SQLite）
      try {
        const { useResourceStore } = await import('@/stores/resource-store')
        useResourceStore.getState().fetchTasksFromApi()
      } catch { /* ignore */ }
    }
  },
}))
