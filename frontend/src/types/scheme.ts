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
export interface Validation {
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
  scheme?: TaskScheme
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
  role_count: number
  edge_count: number
  validation: Validation
}

export function newScheme(): TaskScheme {
  return {
    scheme_id: '',
    name: '',
    version: '1',
    enabled: false,
    trigger_types: [],
    entry_role: '',
    roles: {},
    edges: [],
    infra_deps: [],
    execution_limits: {
      timeout_ms: 60000,
    },
  }
}
