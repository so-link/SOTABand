import type { GraphTrace, GraphResult } from '@/types/graph'
import type { AuditEvent, RunDetail, RunRow, Overview } from '@/types/run'
import { request } from './management'

const path = (id: string) => 'runs/' + encodeURIComponent(id)
export const runApi = {
  graph: (id: string) => request<GraphTrace>(path(id) + '/graph'),
  result: (id: string) => request<GraphResult>(path(id) + '/result'),
  stop: (id: string) =>
    request<{ accepted: boolean; dispatch_blocked?: boolean; code?: string }>(path(id) + '/stop', 'POST'),
  overview: () => request<Overview>('runs/runtime-overview'),
  list: (phase = '', scheme = '', page = 1) =>
    request<{ runs: RunRow[]; total: number; page_size: number }>(
      'runs?' +
        new URLSearchParams({
          page: String(page),
          ...(phase ? { phase } : {}),
          ...(scheme ? { scheme_id: scheme } : {}),
        }),
    ),
  detail: (id: string) => request<RunDetail>(path(id)),
  audit: (id: string, type = '', page = 1) =>
    request<{ events: AuditEvent[]; has_more: boolean }>(
      path(id) +
        '/audit?' +
        new URLSearchParams({ page: String(page), ...(type ? { event_type: type } : {}) }),
    ),
  cancel: (id: string) =>
    request<{ accepted: boolean; dispatch_blocked?: boolean; code?: string }>(path(id) + '/cancel', 'POST'),
}
