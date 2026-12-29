import type { Resource, Admission, JsonMap, GraphScheme } from '@/types/graph'
import type {
  DeploymentDraft,
  DeploymentReport,
  DeploymentView,
  SchemeRow,
  AnyScheme,
  Validation,
} from '@/types/scheme'
import { request } from './management'

const path = (id: string) => 'schemes/' + encodeURIComponent(id)
export const schemeApi = {
  resources: () => request<{ resources: Resource[] }>('schemes/graph/resources'),
  start: (id: string, payload: JsonMap) => request<Admission>(path(id) + '/runs', 'POST', { payload }),
  debug: (scheme: GraphScheme, payload: JsonMap, mock_tools: JsonMap) =>
    request<Admission>(path(scheme.scheme_id) + '/debug-runs', 'POST', { scheme, payload, mock_tools }),
  list: () =>
    request<{ schemes: SchemeRow[]; capabilities: string[]; deployment: DeploymentView }>('schemes'),
  preview: (draft: DeploymentDraft) => request<DeploymentReport>('schemes/deployment/preview', 'POST', draft),
  get: (id: string) => request<AnyScheme>(path(id)),
  save: (s: AnyScheme, create: boolean) =>
    request<AnyScheme>(create ? 'schemes' : path(s.scheme_id), create ? 'POST' : 'PUT', s),
  remove: (id: string) => request<{ ok: boolean }>(path(id), 'DELETE'),
  validate: (s: AnyScheme) => request<Validation>(path(s.scheme_id) + '/validate', 'POST', s),
  enable: (id: string, enabled: boolean) =>
    request<AnyScheme>(path(id) + (enabled ? '/enable' : '/disable'), 'POST'),
}
