import { create } from 'zustand'
import { schemeApi } from '@/services/api/scheme'
import {
  newScheme,
  type DeploymentView,
  type SchemeRow,
  type TaskScheme,
  type Validation,
} from '@/types/scheme'

type Command = 'save' | 'validate' | 'delete'
interface SchemeState {
  rows: SchemeRow[]
  capabilities: string[]
  deployment: DeploymentView | null
  draft: TaskScheme | null
  creating: boolean
  dirty: boolean
  busy: boolean
  report: Validation | null
  error: string
  notice: string
  revision: number
  load: () => Promise<void>
  open: (id: string) => Promise<void>
  begin: (copy: boolean) => void
  edit: (patch: Partial<TaskScheme>) => void
  run: (command: Command) => Promise<void>
  toggleRow: (row: Pick<SchemeRow, 'scheme_id' | 'enabled'>) => Promise<void>
  reset: () => void
}
const empty = {
  rows: [],
  capabilities: [],
  deployment: null,
  draft: null,
  creating: false,
  dirty: false,
  busy: false,
  report: null,
  error: '',
  notice: '',
  revision: 0,
}
export const useSchemeStore = create<SchemeState>((set, get) => {
  let seq = 0
  async function perform(fn: () => Promise<Partial<SchemeState>>) {
    if (get().busy) return
    const key = ++seq
    set({ busy: true, error: '', notice: '' })
    try {
      const result = await fn()
      if (key === seq) set(result)
    } catch (err) {
      if (key === seq) set({ error: String(err instanceof Error ? err.message : err) })
    } finally {
      if (key === seq) set({ busy: false })
    }
  }
  const select = (draft: TaskScheme | null, rows: SchemeRow[]) => ({
    draft,
    dirty: false,
    creating: false,
    revision: get().revision + 1,
    report: rows.find((r) => r.scheme_id === draft?.scheme_id)?.validation ?? null,
  })
  return {
    ...empty,
    reset: () => {
      seq++
      set(empty)
    },
    load: () =>
      perform(async () => {
        const { schemes: rows, ...environment } = await schemeApi.list()
        const draft = get().draft
        if (draft && get().dirty) return { rows, ...environment, report: null }
        const id = rows.find((s) => s.scheme_id === draft?.scheme_id)?.scheme_id ?? rows[0]?.scheme_id
        return { rows, ...environment, ...select(id ? await schemeApi.get(id) : null, rows) }
      }),
    open: (id) => perform(async () => select(await schemeApi.get(id), get().rows)),
    begin: (copy) => {
      const prev = get().draft
      const draft =
        copy && prev
          ? { ...prev, scheme_id: prev.scheme_id + '-copy', enabled: false, name: prev.name + ' 副本' }
          : newScheme()
      set({ ...select(draft, []), creating: true, dirty: true, error: '', notice: '' })
    },
    edit: (patch) => {
      const draft = get().draft
      if (draft) set({ draft: { ...draft, ...patch }, dirty: true, report: null, notice: '', error: '' })
    },
    toggleRow: (row) =>
      perform(async () => {
        if (get().dirty) throw new Error('请先保存修改')
        const next = await schemeApi.enable(row.scheme_id, !row.enabled)
        const { schemes: rows, ...environment } = await schemeApi.list()
        return {
          rows,
          ...environment,
          ...select(next, rows),
          notice: next.enabled ? '方案已启用 · 需发布后在板端加载' : '方案已停用 · 未更改运行中的板端',
        }
      }),
    run: (command) =>
      perform(async () => {
        const { draft, creating } = get()
        if (!draft) return {}
        const id = draft.scheme_id
        if (!/^[\p{L}\p{N}_-]+$/u.test(id)) throw new Error('方案 ID 仅可使用文字、数字、下划线或短横线')
        if (command === 'validate') return { report: await schemeApi.validate(draft) }
        let next: TaskScheme | null = null
        if (command === 'delete') await schemeApi.remove(id)
        else next = await schemeApi.save(draft, creating)
        const { schemes: rows, ...environment } = await schemeApi.list()
        if (!next && rows.length) next = await schemeApi.get(rows[0].scheme_id)
        const notice = command === 'delete' ? '方案已删除' : '方案已保存'
        return { rows, ...environment, ...select(next, rows), notice }
      }),
  }
})
