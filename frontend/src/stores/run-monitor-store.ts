import { create } from 'zustand'
import { runApi } from '@/services/api/run'
import type { AuditEvent, RunDetail, RunRow, Overview } from '@/types/run'

interface Monitor {
  overview: Overview | null
  rows: RunRow[]
  total: number
  page: number
  pageSize: number
  phase: string
  scheme: string
  selected: string
  detail: RunDetail | null
  events: AuditEvent[]
  eventType: string
  auditPage: number
  more: boolean
  auto: boolean
  busy: boolean
  cancelling: boolean
  error: string
  message: string
  updated: number
  refresh: () => Promise<void>
  filter: (
    params: Partial<Pick<Monitor, 'phase' | 'scheme' | 'page' | 'selected' | 'eventType' | 'auditPage'>>,
  ) => void
  cancel: (run: RunRow) => Promise<void>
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
  cancelling: false,
  error: '',
  message: '',
  updated: 0,
}
export const useRunMonitor = create<Monitor>((set, get) => {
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
          runApi.overview(),
          runApi.list(phase, scheme, page),
        ])
        if (ticket !== request) return
        const rows = list.runs
        const id = rows.find((r) => r.run_id === selected)?.run_id || rows[0]?.run_id || ''
        const current = id === selected ? auditPage : 1
        const [detail, audit] = id
          ? await Promise.all([runApi.detail(id), runApi.audit(id, eventType, current)])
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
    cancel: async (m) => {
      if (get().cancelling) return
      const owner = identity
      set({ cancelling: true, message: '' })
      try {
        const response = await (get().overview?.source === 'workbench' ? runApi.stop : runApi.cancel)(m.run_id)
        if (owner === identity) set({ message: response.accepted && response.dispatch_blocked ? '取消已受理，已阻断新调用' : `取消未确认 · ${response.code}` })
      } catch (e) {
        if (owner === identity) set({ message: String(e) })
      } finally {
        if (owner === identity) {
          set({ cancelling: false })
          void get().refresh()
        }
      }
    },
  }
})
