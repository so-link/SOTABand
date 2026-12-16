import { create } from 'zustand'
import { missionApi } from '@/services/api/mission'
import type { AuditEvent, MissionDetail, MissionRow, Overview } from '@/types/mission'

interface Monitor {
  overview: Overview | null
  rows: MissionRow[]
  total: number
  page: number
  pageSize: number
  phase: string
  scheme: string
  selected: string
  detail: MissionDetail | null
  events: AuditEvent[]
  eventType: string
  auditPage: number
  more: boolean
  auto: boolean
  busy: boolean
  aborting: boolean
  error: string
  message: string
  updated: number
  refresh: () => Promise<void>
  filter: (
    params: Partial<Pick<Monitor, 'phase' | 'scheme' | 'page' | 'selected' | 'eventType' | 'auditPage'>>,
  ) => void
  abort: (mission: MissionRow) => Promise<void>
  reset: () => void
}
const initial = {
  overview: null,
  rows: [],
  total: 0,
  page: 1,
  pageSize: 30,
  phase: '',
  scheme: '',
  selected: '',
  detail: null,
  events: [],
  eventType: '',
  auditPage: 1,
  more: false,
  auto: true,
  busy: false,
  aborting: false,
  error: '',
  message: '',
  updated: 0,
}
export const useMissionMonitor = create<Monitor>((set, get) => {
  let request = 0
  let identity = 0
  return {
    ...initial,
    reset: () => {
      request++
      identity++
      set(initial)
    },
    refresh: async () => {
      const ticket = ++request
      const { phase, scheme, page, selected, eventType, auditPage } = get()
      set({ busy: true })
      try {
        const [overview, list] = await Promise.all([
          missionApi.overview(),
          missionApi.list(phase, scheme, page),
        ])
        if (ticket !== request) return
        const rows = list.missions
        const id = rows.find((r) => r.mission_id === selected)?.mission_id || rows[0]?.mission_id || ''
        const current = id === selected ? auditPage : 1
        const [detail, audit] = id
          ? await Promise.all([missionApi.detail(id), missionApi.audit(id, eventType, current)])
          : [null, null]
        if (ticket !== request) return
        set({
          overview,
          rows,
          total: list.total,
          pageSize: list.page_size,
          selected: id,
          detail,
          events: audit?.events ?? [],
          more: !!audit?.has_more,
          auditPage: current,
          error: '',
          updated: Date.now(),
        })
      } catch (e) {
        if (ticket === request) set({ error: String(e), overview: null })
      } finally {
        if (ticket === request) set({ busy: false })
      }
    },
    filter: (params) => {
      const different = 'phase' in params || 'scheme' in params || 'page' in params
      set({
        ...(different ? { selected: '', page: 1, rows: [] } : {}),
        auditPage: 1,
        detail: null,
        events: [],
        message: '',
        ...params,
      })
      void get().refresh()
    },
    abort: async (m) => {
      if (get().aborting) return
      const owner = identity
      set({ aborting: true, message: '' })
      try {
        const response = await missionApi.abort(m.mission_id, m.authority_epoch)
        if (owner === identity) set({ message: response.ok ? '任务已中止' : `中止未确认 · ${response.code}` })
      } catch (e) {
        if (owner === identity) set({ message: String(e) })
      } finally {
        if (owner === identity) {
          set({ aborting: false })
          void get().refresh()
        }
      }
    },
  }
})
