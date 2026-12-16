import type { AuditEvent, MissionDetail, MissionRow, OutboxRecord, Overview } from '@/types/mission'
import { request } from './management'

const path = (id: string) => 'missions/' + encodeURIComponent(id)
export const missionApi = {
  overview: () => request<Overview>('missions/runtime-overview'),
  list: (phase = '', scheme = '', page = 1) =>
    request<{ missions: MissionRow[]; total: number; page_size: number }>(
      'missions?' +
        new URLSearchParams({
          page: String(page),
          ...(phase ? { phase } : {}),
          ...(scheme ? { scheme_id: scheme } : {}),
        }),
    ),
  detail: (id: string) => request<MissionDetail>(path(id)),
  audit: (id: string, type = '', page = 1) =>
    request<{ events: AuditEvent[]; has_more: boolean }>(
      path(id) +
        '/audit?' +
        new URLSearchParams({ page: String(page), ...(type ? { event_type: type } : {}) }),
    ),
  outbox: (status = '', page = 1) =>
    request<{ outbox: OutboxRecord[]; total: number }>(
      'missions/outbox?' + new URLSearchParams({ page: String(page), ...(status ? { status } : {}) }),
    ),
  abort: (id: string, authority_epoch: number) =>
    request<{ ok: boolean; phase?: string; code?: string }>(path(id) + '/abort', 'POST', { authority_epoch }),
}
