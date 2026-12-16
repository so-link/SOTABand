export interface AuthorityState {
  authority_epoch: number
  status: 'LOCAL_HELD' | 'YIELDED_LOCAL_PRIORITY' | 'REVOKED' | 'SUSPENDED'
  holder_mission_id: string | null
  yield_reason: string | null
}
export const phases = [
  'CREATED',
  'RUNNING',
  'CANCELLING',
  'COMPLETED',
  'FAILED',
  'INTERRUPTED',
  'TIMED_OUT',
  'HUMAN_REVIEW',
  'INTERRUPTED_AFTER_RESTART',
] as const
export interface Mission {
  mission_id: string
  alert_id: string
  scheme_id: string
  trigger_type: string
  phase: (typeof phases)[number]
  authority_epoch: number
  deadline_ms: number
  review_count: number
  disposition: string
}
export interface OutboxRecord {
  outbox_id: string
  idempotency_key: string
  target: string
  kind: string
  status: 'PENDING' | 'RETRYING' | 'DELIVERED' | 'EXPIRED_HUMAN_REVIEW'
  created_ms: number
  ttl_ms: number
  attempt_count: number
  payload_json: Record<string, unknown>
}
export type MissionRow = Mission & { holding: boolean; sync_status: OutboxRecord['status'] | 'NONE' }
export interface Artifact {
  file_id: string
  file_name: string
  media_type: string
  upload_state: string
  sha256: string
  quality: Record<string, unknown>
}
export interface MissionDetail {
  mission: Mission
  authority: AuthorityState
  authority_snapshot: AuthorityState | null
  outbox: OutboxRecord[]
  artifacts: Artifact[]
}
export interface AuditEvent {
  id: number
  at_ms: number
  event_type: string
  mission_id: string
  alert_id: string | null
  details: Record<string, unknown>
}
export interface Overview {
  authority: AuthorityState
  enabled_scheme_count: number
  host: { alive: boolean; ready: boolean }
  boundary: { alive: boolean; ready: boolean; agent_id: string | null }
  active_mission: Mission | null
  outbox: { pending: number; expired: number }
  source: 'onboard' | 'workbench'
  can_abort: boolean
}
