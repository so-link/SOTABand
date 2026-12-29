export const phases = ['CREATED', 'RUNNING', 'CANCELLING', 'CANCELLED', 'COMPLETED', 'FAILED', 'TIMED_OUT', 'INTERRUPTED'] as const
export interface RunRow {
  run_id: string
  release_id: string
  scheme_id: string
  scheme_version: string
  trigger_id: string
  trigger_type: string
  trigger_source: string
  initiator: string
  phase: typeof phases[number]
  created_ms: number
  updated_ms: number
  deadline_ms: number
  termination_reason: string
  result_summary: string
  metadata: Record<string, unknown>
}
export interface Overview {
  source: 'workbench' | 'onboard'
  host: { alive: boolean; ready: boolean; release_id?: string }
  services: { service_id: string; agent_id: string; ready: boolean; critical: boolean }[]
  active_runs: RunRow[]
  max_active_runs: number
  enabled_scheme_count: number
  can_stop?: boolean
  can_cancel: boolean
}
export interface AuditEvent {
  id: number
  at_ms: number
  run_id: string
  event_type: string
  actor: string
  source: 'host' | 'agent'
  details: Record<string, unknown>
}
export interface RunDetail {
  run: RunRow
  operations: {
    operation_id: string
    request_id: string
    tool_id: string
    actor: string
    params_digest: string
    dispatch_state: 'not_dispatched' | 'dispatched' | 'completed' | 'unknown'
    status: 'succeeded' | 'failed' | 'rejected' | 'unknown'
    code: string
    updated_ms: number
  }[]
  artifacts: {
    artifact_id: string
    name: string
    media_type: string
    sha256: string
    metadata: Record<string, unknown>
  }[]
}
