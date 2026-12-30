// ============================================================
// 资源层统一类型定义
// ============================================================

/** 资源状态 */
export type ResourceStatus = 'active' | 'deprecated' | 'archived' | 'building'

/** 资源基类 */
export interface BaseResource {
  id: string
  name: string
  description: string
  type: string
  version: string
  status: ResourceStatus
  createdAt: string
  updatedAt: string
  tags: string[]
}

// ---- 数据空间 ----

export interface DataResource extends BaseResource {
  type: 'data'
  format: string           // EDF, CSV, PNG, NPY, etc.
  schema?: Record<string, string>  // column → dtype
  filePath: string
  fileSize: number         // bytes
  source: 'upload' | 'generated' | 'external'
  lineage: string[]        // IDs of upstream data resources
  qualityScore?: number    // 0–100
  // ── 本机可用性 ──
  // 注册表可能包含他人环境的数据集（项目目录从别处复制时会带上 registry.json），
  // 这类条目的 data_path 指向对方机器，本机并没有数据。
  available?: boolean
  dataPathAbs?: string
  fileCountActual?: number
}

// ---- 工具空间 ----

export interface ToolResource extends BaseResource {
  governance?: ToolGovernanceMeta
  deploymentRequiresGateway?: boolean
  type: 'tool'
  category: 'builtin' | 'local' | 'model-wrapper'
  inputSpec: {
    formats: string[]
    schema?: Record<string, string>
  }
  outputSpec: {
    formats: string[]
    schema?: Record<string, string>
  }
  codePath?: string        // 本地工具代码路径
  dependencies: string[]   // pip packages
  runtimeEnv: 'python' | 'node' | 'wasm'
  usageCount: number
  isUserGenerated: boolean // ⭐ 用户探索生成
  relatedModelId?: string
}

// ---- 模型空间 ----

export interface ModelResource extends BaseResource {
  type: 'model'
  framework: string        // PyTorch, ONNX, TensorFlow, etc.
  modelType: 'llm' | 'vision' | 'timeseries' | 'audio' | 'multimodal'
  paramCount?: number
  weightPath: string
  inputFormat: string[]
  outputFormat: string[]
  accuracy?: number
  deploymentStatus: 'registered' | 'deployed' | 'offline'
  relatedToolId?: string   // 关联的调用工具 ID
}

// ---- 智能体空间 ----

export interface AgentResource extends BaseResource {
  governance?: AgentGovernanceMeta
  type: 'agent'
  role: 'interactive' | 'task' | 'orchestrator' | 'observer'
  /** registry 合并视图命中层（后端派生字段）：system=公共/系统层（系统用户拥有，
   *  仅系统身份可改删）、private=我的副本/我创建的。旧值 builtin/shared 仅作兼容
   *  保留（后端已不再派生）。缺省按公共对待（保守）。 */
  source?: 'system' | 'private' | 'builtin' | 'shared'
  capabilities: string     // Markdown 能力描述
  requiredTools: string[]  // 依赖工具 ID 列表
  inputFormat: string
  outputFormat: string
  collaborationProtocol: string
  healthStatus: 'healthy' | 'degraded' | 'offline'
  usageExample?: string
}

// ---- 用户空间 ----

export interface UserResource extends BaseResource {
  type: 'user'
  email: string
  role: 'admin' | 'developer' | 'viewer'
  tenantId: string
  resourceQuota: {
    maxStorage: number
    maxConcurrentTasks: number
    maxAgents: number
  }
  explorationHistory: string[]  // 任务 ID 列表
}

// ---- 任务空间 ----

export type TaskState = 'pending' | 'running' | 'done' | 'failed' | 'cancelled'

export interface TaskResource extends BaseResource {
  type: 'task'
  state: TaskState
  currentStep: number
  totalSteps: number
  progress: number         // 0–100
  startedAt?: string
  finishedAt?: string
  relatedResourceIds: string[]
  executionLog: string[]
  workflowDef?: string     // Markdown 编排文件
}

// ---- 联合类型 ----

export type Resource =
  | DataResource
  | ToolResource
  | ModelResource
  | AgentResource
  | UserResource
  | TaskResource

export type ResourceType = Resource['type']

export type Trust = 'standard' | 'trusted_boundary'
export type Isolation = 'stateless_shared' | 'per_run' | 'stateful_resident'

export interface AgentGovernanceMeta {
  uses_llm?: boolean | null
  lifecycle: 'resident' | 'on_demand'
  access_mode: 'bus' | 'http'
  decision_mode: 'rule' | 'llm' | 'hybrid'
  state_isolation: Isolation
  trust_level: Trust
  capabilities_required: string[]
  allowed_http: boolean
}

export interface ToolGovernanceMeta {
  uses_llm?: boolean | null
  execution_mode: 'one_shot' | 'worker'
  concurrency_limit: number
  side_effect: 'none' | 'idempotent' | 'non_idempotent' | 'unknown'
  retry_policy: 'never' | 'before_dispatch'
  trust_level: Trust
  allowed_callers: string[]
  requires_capabilities: string[]
  max_debug_rounds: number | null
}

export function requiresGateway(v?: ToolGovernanceMeta, deployed?: boolean) {
  return Boolean(deployed || v?.allowed_callers.length || v?.side_effect === 'non_idempotent')
}

export const agentDefaults: AgentGovernanceMeta = {
  lifecycle: 'on_demand', access_mode: 'bus', decision_mode: 'rule',
  state_isolation: 'per_run', trust_level: 'standard',
  capabilities_required: [], allowed_http: false, uses_llm: null,
}
export const toolDefaults: ToolGovernanceMeta = {
  execution_mode: 'one_shot', concurrency_limit: 1, side_effect: 'unknown', retry_policy: 'never',
  trust_level: 'standard', allowed_callers: [], requires_capabilities: [], max_debug_rounds: null, uses_llm: null,
}
