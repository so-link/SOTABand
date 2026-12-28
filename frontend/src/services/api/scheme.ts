import type {
  DeploymentDraft,
  DeploymentReport,
  DeploymentView,
  SchemeRow,
  TaskScheme,
  Validation,
} from '@/types/scheme'
import { request } from './management'

const path = (id: string) => 'schemes/' + encodeURIComponent(id)
export const schemeApi = {
  list: () =>
    request<{ schemes: SchemeRow[]; capabilities: string[]; deployment: DeploymentView }>('schemes'),
  preview: (draft: DeploymentDraft) => request<DeploymentReport>('schemes/deployment/preview', 'POST', draft),
  get: (id: string) => request<TaskScheme>(path(id)),
  save: (s: TaskScheme, create: boolean) =>
    request<TaskScheme>(create ? 'schemes' : path(s.scheme_id), create ? 'POST' : 'PUT', s),
  remove: (id: string) => request<{ ok: boolean }>(path(id), 'DELETE'),
  validate: (s: TaskScheme) => request<Validation>(path(s.scheme_id) + '/validate', 'POST', s),
  enable: (id: string, enabled: boolean) =>
    request<TaskScheme>(path(id) + (enabled ? '/enable' : '/disable'), 'POST'),
}
