export const field =
  'w-full min-w-0 rounded-md border border-maia-border-light bg-maia-bg px-2 py-1.5 text-xs text-maia-text outline-none focus:border-maia-accent disabled:opacity-75'
export const action =
  'inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-md px-2 py-1.5 text-xs font-medium text-maia-text-secondary hover:text-maia-text hover:bg-maia-sidebar-hover disabled:opacity-40 disabled:cursor-not-allowed'
export const primary =
  'inline-flex items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium text-white bg-maia-accent hover:bg-maia-accent-hover disabled:opacity-40'
export const chip =
  'inline-flex items-center rounded border border-current/15 bg-current/5 px-1.5 py-0.5 text-[11px] leading-tight'
export const grid = 'grid gap-3 grid-cols-[repeat(auto-fit,minmax(min(155px,100%),1fr))]'
export const isolation = ['per_mission', 'stateless_shared', 'stateful_resident'] as const
export const risks = ['R0', 'R1', 'R2', 'R3'] as const

export function parseObject(text: string): Record<string, unknown> | null {
  try {
    const value = JSON.parse(text)
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null
  } catch {
    return null
  }
}
