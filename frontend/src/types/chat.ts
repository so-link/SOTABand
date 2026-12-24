// ============================================================
// 对话类型定义
// ============================================================

/** 消息角色 */
export type MessageRole = 'user' | 'agent' | 'system'

/** 内联卡片类型 */
export type CardType =
  | 'data-preview'
  | 'tool-match'
  | 'tool-confirm'
  | 'mode-selection'
  | 'code-review'
  | 'execution-progress'
  | 'result-summary'
  | 'orchestration-preview'
  | 'create-tool'
  | 'add-workspace-tool'
  | 'platform-confirm'
  | 'platform-result'
  | 'task-progress'

/** 内联卡片数据 */
export interface InlineCard {
  id: string
  type: CardType
  title: string
  summary: string
  data: Record<string, unknown>  // 卡片类型相关的具体数据
}

/** Agent 执行步骤（时间线展示用） */
export interface ChatStep {
  /** 步骤标识，同一 id 的多次事件按最新状态覆盖（running → done/error） */
  id: string
  text: string
  status: 'running' | 'done' | 'error'
  /** 工具调用步骤对应的工具 id（仅 call_tool 步骤有，用于前端只给机器人工具显示实时进度） */
  tool?: string
  /** 本次调用的运行标识（仅 call_tool 步骤有；机器人工具实时进度按它隔离/过滤） */
  run?: string
  /** running 开始时间戳（ms），用于计算耗时 */
  startedAt?: number
  /** done/error 时的耗时（ms） */
  durationMs?: number
}

/** 附件信息 */
export interface FileAttachment {
  id: string
  fileName: string
  filePath: string
  fileSize: number
  format: string
  /** 平台文件凭证（「我的文件」）；数据集文件留空，走 filePath */
  fileId?: string
}

/** 单条消息 */
export interface Message {
  id: string
  role: MessageRole
  content: string
  timestamp: string
  cards?: InlineCard[]
  attachments?: FileAttachment[]
  steps?: ChatStep[]
}

/** 创建消息的输入 */
export interface CreateMessageInput {
  content: string
  attachments?: FileAttachment[]
  workspaceToolIds?: string[]
  sessionId?: string
  /** 隐藏轮次标记："platform_receipt" = 前端代发平台操作回执，UI 不显示用户消息 */
  kind?: string
  /** 网关回执 {tool, status, summary, result, error}，供助手解读 */
  receipt?: Record<string, unknown>
}
