/** V6 业务流程图（规范流程 + Agent 代码步骤） */

export interface BusinessFlowIO {
  name: string
  type?: string
  required?: string
  desc?: string
}

export interface BusinessFlowStep {
  id: string
  label: string
  detail?: string
}

export interface BusinessFlowCall {
  kind: string
  label: string
  step_id?: string
  detail?: string
}

export interface BusinessFlowError {
  label: string
  detail?: string
  step_id?: string
}

export interface BusinessFlowGraph {
  available: boolean
  reason?: string
  kind?: string
  title?: string
  inputs?: BusinessFlowIO[]
  outputs?: BusinessFlowIO[]
  steps?: BusinessFlowStep[]
  calls?: BusinessFlowCall[]
  errors?: BusinessFlowError[]
  mermaid?: string
  truncated?: boolean
  cached?: boolean
}
