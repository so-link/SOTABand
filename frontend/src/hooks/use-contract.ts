import { useEffect, useState } from 'react'
import { agentApi } from '@/services/api/agent'
import { toolApi } from '@/services/api/tool'
import type { ResourceContract } from '@/types/graph'

export function useContract(kind: 'agent' | 'tool', md: string) {
  const [data, set] = useState<{ contract: ResourceContract | null; error?: string }>({ contract: null })
  useEffect(() => {
    if (!/^contract\s*:/m.test(md)) {
      set({ contract: null })
      return
    }
    let alive = true
    const timer = window.setTimeout(async () => {
      try {
        const res = await (kind === 'agent' ? agentApi : toolApi).contract(md)
        if (alive) set(res)
      } catch (e) {
        if (alive) set({ contract: null, error: String(e) })
      }
    }, 300)
    return () => {
      alive = false
      window.clearTimeout(timer)
    }
  }, [kind, md])
  return data
}
