export type JsonMap = Record<string, unknown>
export type Fields = Record<string, FieldSpec>
export interface FieldSpec {
  type: 'string' | 'integer' | 'number' | 'boolean' | 'null' | 'object' | 'array'
  semantic?: 'file_path' | 'image_path' | 'video_path' | 'audio_path' | null
  required?: boolean
  nullable?: boolean
  default?: unknown
  description?: string
  fields?: Fields
  items?: FieldSpec
}
export interface Port {
  fields?: Fields
}
export interface ResourceContract {
  version?: 2
  entries: Record<string, Port & { exit_mode?: 'any' | 'single'; outcomes?: string[][] }>
  exits: Record<string, Port>
  required_tools?: string[]
  protocol_mode?: 'simple' | 'ports'
}
export interface Resource {
  kind: 'agent' | 'tool'
  id: string
  contract: ResourceContract
}
export interface Position {
  x: number
  y: number
}
export type GraphNode = { node_id: string; alias: string; position?: Position | null } & (
  | { kind: 'start' | 'end'; fields: Fields }
  | { kind: 'agent'; agent_id: string }
  | { kind: 'tool'; tool_id: string }
)
export interface PortRef {
  node: string
  port: string
}
export type ValueSource =
  | { source: 'constant'; value: unknown }
  | ({ field: string; pointer?: string } & ({ source: 'edge' | 'start' } | ({ source: 'output' } & PortRef)))
export interface GraphEdge {
  edge_id: string
  from_port: PortRef
  to_port: PortRef
  mapping: Record<string, ValueSource>
}
export interface JoinGroup {
  join_id: string
  target_node: string
  target_port: string
  edge_ids: string[]
}
export interface GraphScheme {
  schema_version: 2
  scheme_id: string
  name: string
  version: string
  enabled: boolean
  trigger_types: string[]
  infra_deps: string[]
  execution_limits: {
    timeout_ms: number
    dispatch_rate_per_sec?: number
    dispatch_burst?: number
    max_activations?: number
  }
  nodes: GraphNode[]
  edges: GraphEdge[]
  joins: JoinGroup[]
}
export interface CompileDiagnostic {
  severity: 'error' | 'warning'
  code: string
  message: string
  node_id?: string | null
  edge_id?: string | null
  port?: string | null
  field?: string | null
}
export interface Activation {
  node_id: string
  activation_id: string
  alias: string
  kind: GraphNode['kind']
  entry_port: string
  selected_exits: string[]
  inputs: JsonMap | null
  outputs: JsonMap | null
  started_ms: number
  finished_ms: number | null
  status: string
  error: JsonMap | null
}
export interface GraphTrace {
  graph: GraphScheme
  run_id: string
  phase: string
  total: number
  omitted: number
  activations: Activation[]
}
export interface GraphResult {
  run_id: string
  phase: string
  result: JsonMap | null
  termination_reason: string
  result_summary: string
}
export interface Admission {
  accepted: boolean
  code: string
  run_id: string
  phase: string
}
export const label = (n: GraphNode) => n.alias || n.node_id
export const fieldLabel = (f: FieldSpec) =>
  (f.semantic || f.type) + (f.nullable ? ' | null' : '') + (f.required === false ? ' · 可选' : ' *')
export const resourceId = (n: GraphNode) =>
  n.kind === 'agent' ? n.agent_id : n.kind === 'tool' ? n.tool_id : ''
export function ports(n: GraphNode | undefined, resources: Resource[]): ResourceContract {
  if (n?.kind === 'start') return { entries: {}, exits: { out: { fields: n.fields } } }
  if (n?.kind === 'end') return { entries: { in: { fields: n.fields } }, exits: {} }
  return (
    resources.find((r) => n && r.kind === n.kind && r.id === resourceId(n))?.contract ?? {
      entries: {},
      exits: {},
    }
  )
}
export const newId = (prefix: string) => prefix + '_' + crypto.getRandomValues(new Uint32Array(2)).join('')

export function initialValues(fields: Fields, values: JsonMap = {}) {
  const entries = Object.entries(fields).flatMap(([key, f]) => {
    const v = Object.hasOwn(values, key) ? values[key] : f.default
    return v === undefined ? [] : [[key, typeof v === 'string' ? v : JSON.stringify(v)] as const]
  })
  return Object.fromEntries(entries) as Record<string, string>
}

export function readFields(fields: Fields, values: Record<string, string>) {
  const data: JsonMap = Object.create(null)
  for (const [key, f] of Object.entries(fields)) {
    const raw = values[key] ?? ''
    if (raw === '' && f.required === false) continue
    if (f.type === 'string') data[key] = raw
    else if (f.type === 'null') data[key] = null
    else {
      try {
        data[key] = JSON.parse(raw)
      } catch {
        throw new Error('请填写 ' + key + ' 的 ' + f.type + ' 值')
      }
    }
  }
  return data
}
