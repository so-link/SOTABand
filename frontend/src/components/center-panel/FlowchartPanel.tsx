import { X } from 'lucide-react'
import type { FlowchartEdge, FlowchartGraph, FlowchartNode } from '@/types/flowchart'

const NODE_W = 150
const NODE_H = 36
const GAP_X = 56
const GAP_Y = 24
const PAD = 14

interface Pos { x: number; y: number }

function computeLayout(nodes: FlowchartNode[], edges: FlowchartEdge[]) {
  const ids = new Set(nodes.map((n) => n.id))
  const incoming: Record<string, number> = {}
  for (const n of nodes) incoming[n.id] = 0
  for (const e of edges) {
    if (ids.has(e.from) && ids.has(e.to)) incoming[e.to] = (incoming[e.to] || 0) + 1
  }

  const level: Record<string, number> = {}
  const roots = nodes.filter((n) => (incoming[n.id] || 0) === 0).map((n) => n.id)
  const queue = roots.length ? roots : [nodes[0]?.id].filter(Boolean) as string[]
  for (const id of queue) level[id] = 0

  // 最长路径分层；max 8 层防止环把坐标推飞
  for (let guard = 0; guard < nodes.length * 2; guard++) {
    let changed = false
    for (const e of edges) {
      if (!ids.has(e.from) || !ids.has(e.to)) continue
      const lf = level[e.from]
      if (lf === undefined) continue
      const next = Math.min(lf + 1, 8)
      if (level[e.to] === undefined || next > level[e.to]) {
        level[e.to] = next
        changed = true
      }
    }
    if (!changed) break
  }
  for (const n of nodes) if (level[n.id] === undefined) level[n.id] = 0

  const groups: Record<number, string[]> = {}
  for (const n of nodes) {
    const l = level[n.id]
    ;(groups[l] ||= []).push(n.id)
  }

  const pos: Record<string, Pos> = {}
  let maxRows = 1
  let maxLevel = 0
  for (const [lvl, group] of Object.entries(groups)) {
    const l = Number(lvl)
    maxLevel = Math.max(maxLevel, l)
    maxRows = Math.max(maxRows, group.length)
    group.forEach((id, i) => {
      pos[id] = { x: PAD + l * (NODE_W + GAP_X), y: PAD + i * (NODE_H + GAP_Y) }
    })
  }

  return {
    pos,
    width: PAD * 2 + maxLevel * (NODE_W + GAP_X) + NODE_W,
    height: PAD * 2 + maxRows * (NODE_H + GAP_Y) - GAP_Y,
  }
}

function nodeStyle(kind: FlowchartNode['kind']) {
  if (kind === 'entry') return { fill: 'rgba(88,166,255,0.16)', stroke: '#58a6ff', text: '#c9d1d9' }
  if (kind === 'external') return { fill: '#161b22', stroke: '#3d444d', text: '#8b949e' }
  return { fill: '#161b22', stroke: '#30363d', text: '#c9d1d9' }
}

export function FlowchartPanel({
  graph, busy, onClose,
}: {
  graph: FlowchartGraph | null
  busy: boolean
  onClose: () => void
}) {
  const nodes = graph?.nodes || []
  const edges = graph?.edges || []
  const layout = graph?.available && nodes.length ? computeLayout(nodes, edges) : null

  return (
    <div className="mt-2 rounded-lg border border-maia-border bg-maia-surface p-2 shrink-0">
      <div className="flex items-center justify-between mb-1">
        <span className="text-[12px] font-medium text-maia-text-secondary">代码流程图（参考）</span>
        <button onClick={onClose} title="收起流程图">
          <X className="h-3 w-3 text-maia-text-muted" />
        </button>
      </div>

      {busy && <p className="text-[12px] text-maia-text-muted py-1">生成中…</p>}

      {!busy && graph && !graph.available && (
        <p className="text-[12px] text-maia-text-muted py-1">
          {graph.reason || '无法生成流程图，不影响代码查看'}
        </p>
      )}

      {!busy && layout && (
        <div className="overflow-auto rounded bg-maia-bg border border-maia-border-light">
          <svg width={layout.width} height={layout.height} className="block">
            <defs>
              <marker id="fc-arrow" viewBox="0 0 10 10" refX="9" refY="5"
                markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 0 L 10 5 L 0 10 z" fill="#58a6ff" />
              </marker>
            </defs>
            {edges.map((e, i) => {
              const a = layout.pos[e.from]
              const b = layout.pos[e.to]
              if (!a || !b) return null
              const x1 = a.x + NODE_W
              const y1 = a.y + NODE_H / 2
              const x2 = b.x
              const y2 = b.y + NODE_H / 2
              const back = x2 <= x1
              const d = back
                ? `M ${x1} ${y1} C ${x1 + 40} ${y1 + 40}, ${x2 - 40} ${y2 + 40}, ${x2} ${y2}`
                : `M ${x1} ${y1} C ${x1 + 32} ${y1}, ${x2 - 32} ${y2}, ${x2} ${y2}`
              return (
                <path key={`${e.from}-${e.to}-${i}`} d={d} fill="none"
                  stroke="#58a6ff" strokeOpacity={0.55} strokeWidth={1.2}
                  markerEnd="url(#fc-arrow)" />
              )
            })}
            {nodes.map((n) => {
              const p = layout.pos[n.id]
              if (!p) return null
              const s = nodeStyle(n.kind)
              const label = n.label.length > 18 ? `${n.label.slice(0, 17)}…` : n.label
              return (
                <g key={n.id}>
                  <rect x={p.x} y={p.y} width={NODE_W} height={NODE_H} rx={6}
                    fill={s.fill} stroke={s.stroke} strokeWidth={1} />
                  <text x={p.x + NODE_W / 2} y={p.y + NODE_H / 2 + 4}
                    textAnchor="middle" fontSize={11} fill={s.text} fontFamily="monospace">
                    {label}
                  </text>
                  {n.detail ? (
                    <text x={p.x + NODE_W / 2} y={p.y + NODE_H - 4}
                      textAnchor="middle" fontSize={9} fill="#8b949e">
                      {n.detail}
                    </text>
                  ) : null}
                </g>
              )
            })}
          </svg>
        </div>
      )}

      {!busy && graph?.truncated && (
        <p className="mt-1 text-[11px] text-maia-text-muted">节点较多，已截断显示。</p>
      )}
    </div>
  )
}
