import type { GraphScheme, CompileDiagnostic } from './graph'
import type { Isolation } from './resources'

export interface RoleBinding {
  agent_id: string
  state_isolation: Isolation
  required: boolean
  max_concurrency: number
  allowed_tools: string[]
}
export interface CollaborationEdge {
  from_role: string
  to_role: string
  kind: 'rpc' | 'publish'
  methods: string[]
  channels: string[]
}
export interface ExecutionLimits {
  timeout_ms: number
}
export interface TaskScheme {
  scheme_id: string
  name: string
  version: string
  enabled: boolean
  trigger_types: string[]
  entry_role: string
  roles: Record<string, RoleBinding>
  edges: CollaborationEdge[]
  infra_deps: string[]
  execution_limits: ExecutionLimits
}
export type AnyScheme = GraphScheme | TaskScheme
export interface Validation {
  diagnostics?: CompileDiagnostic[]
  valid: boolean
  errors: string[]
  warnings: string[]
}
export interface ServiceDeclaration {
  service_id: string
  agent_id: string
  critical: boolean
  allowed_http: boolean
}
export interface DeploymentView {
  deployment_id: string
  revision: string | null
  configured: boolean
  path: string | null
  services: ServiceDeclaration[]
}
export interface DeploymentDraft {
  revision: string
  services: ServiceDeclaration[]
  capabilities: string[]
  scheme?: AnyScheme
}
export interface DeploymentReport {
  document: Record<string, unknown>
  errors: string[]
  warnings: string[]
}
export interface SchemeRow extends Pick<
  TaskScheme,
  'scheme_id' | 'name' | 'version' | 'enabled' | 'trigger_types'
> {
  schema_version?: 2
  node_count?: number
  role_count: number
  edge_count: number
  validation: Validation
}

export function newScheme(): GraphScheme {
  return {
    schema_version: 2,
    scheme_id: '',
    name: '',
    version: '1',
    enabled: false,
    trigger_types: [],
    infra_deps: [],
    execution_limits: { timeout_ms: 60000 },
    nodes: [
      { kind: 'start', node_id: 'start', alias: '开始', fields: {}, position: { x: 32, y: 104 } },
      { kind: 'end', node_id: 'end', alias: '结束', fields: {}, position: { x: 552, y: 104 } },
    ],
    edges: [],
    joins: [],
  }
}
