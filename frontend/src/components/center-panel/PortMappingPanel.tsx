import { useState } from 'react'
import { Trash2 } from 'lucide-react'
import {
  fieldLabel,
  label,
  newId,
  ports,
  type GraphEdge,
  type GraphScheme,
  type Resource,
  type ValueSource,
  type Fields,
} from '@/types/graph'
import { action, field } from './management-style'

function Constant({
  value,
  set,
  invalid,
}: {
  value: unknown
  set: (v: unknown) => void
  invalid: (bad: boolean) => void
}) {
  const [text, write] = useState(() => JSON.stringify(value))
  const [bad, warn] = useState(false)
  return (
    <>
      <textarea
        className={field + ' font-mono'}
        aria-label="常量 JSON"
        value={text}
        onChange={(e) => {
          const raw = e.target.value
          write(raw)
          try {
            set(JSON.parse(raw))
            warn(false)
            invalid(false)
          } catch {
            warn(true)
            invalid(true)
          }
        }}
      />
      {bad && <p className="text-maia-danger">请输入合法 JSON，字符串需加双引号。</p>}
    </>
  )
}

interface Props {
  scheme: GraphScheme
  edge: GraphEdge
  resources: Resource[]
  edit: (patch: Partial<GraphScheme>) => void
  select: (eid: string) => void
  remove: () => void
  invalid: (bad: boolean) => void
}

export function PortMappingPanel({ scheme, edge, resources, edit, select, remove, invalid }: Props) {
  const find = (id: string) => scheme.nodes.find((n) => n.node_id === id)
  const { node, port } = edge.to_port
  const target = find(node)
  const fields = ports(target, resources).entries[port]?.fields ?? {}
  const incoming = scheme.edges.filter((e) => e.to_port.node === node && e.to_port.port === port)
  const group = scheme.joins.find((j) => j.edge_ids.includes(edge.edge_id))
  const sources = scheme.nodes.filter((n) => n.kind !== 'end' && n.kind !== 'start')
  const [bad, setBad] = useState<string[]>([])
  function mark(key: string, flag: boolean) {
    const keys = bad.filter((k) => k !== key)
    if (flag) keys.push(key)
    setBad(keys)
    invalid(keys.length > 0)
  }
  function update(key: string, value?: ValueSource) {
    const mapping = { ...edge.mapping }
    if (value) mapping[key] = value
    else delete mapping[key]
    edit({ edges: scheme.edges.map((e) => (e === edge ? { ...e, mapping } : e)) })
  }
  function toggleJoin() {
    if (group) {
      edit({ joins: scheme.joins.filter((j) => j !== group) })
      return
    }
    const ids = incoming
      .filter((e) => !scheme.joins.some((j) => j.edge_ids.includes(e.edge_id)))
      .map((e) => e.edge_id)
    if (ids.length >= 2)
      edit({
        joins: [
          ...scheme.joins,
          { join_id: newId('join'), target_node: node, target_port: port, edge_ids: ids },
        ],
      })
  }
  const upstream = (id: string) => {
    const n = find(id)
    return n ? label(n) : id
  }
  return (
    <div className="space-y-3">
      <strong>
        映射至 {upstream(node)} · {port}
      </strong>
      <select
        className={field}
        disabled={!!bad.length}
        value={edge.edge_id}
        onChange={(e) => select(e.target.value)}
      >
        {incoming.map((e) => (
          <option key={e.edge_id} value={e.edge_id}>
            {upstream(e.from_port.node)} · {e.from_port.port} → {port}
          </option>
        ))}
      </select>
      {incoming.length > 1 && (
        <div className="rounded-md bg-maia-bg p-2">
          <p>
            {group ? '拼盘 · ' + group.edge_ids.length + ' 路到齐后触发一次' : '独立到达 · 每条入边单独触发'}
          </p>
          <button className={action + ' text-maia-accent'} onClick={toggleJoin}>
            {group ? '拆为独立触发' : '合并未分组入边为拼盘'}
          </button>
        </div>
      )}
      {Object.keys(edge.mapping)
        .filter((k) => !(k in fields))
        .map((k) => (
          <button key={k} className={action + ' text-maia-danger'} onClick={() => update(k)}>
            移除未知字段 {k}
          </button>
        ))}
      {Object.entries(fields).map(([key, f]) => {
        const v = edge.mapping[key]
        const sibling = incoming.find(
          (e) => e !== edge && group?.edge_ids.includes(e.edge_id) && e.mapping[key],
        )
        const ref = v?.source === 'output' ? v : edge.from_port
        const start = scheme.nodes.find((n) => n.kind === 'start')
        const exits = ports(find(ref.node), resources).exits
        const options: Fields =
          (v?.source === 'start' ? ports(start, resources).exits.out : exits[ref.port])?.fields ?? {}
        const set = (value?: ValueSource) => update(key, value)
        return (
          <div key={key} className="space-y-1.5 border-t border-maia-border pt-2">
            <div className="break-all">
              {key} <span className="text-maia-text-muted">{fieldLabel(f)}</span>
            </div>
            {sibling && <p className="text-maia-accent">由 {upstream(sibling.from_port.node)} 提供</p>}
            <select
              className={field}
              value={v?.source ?? ''}
              onChange={(e) => {
                const source = e.target.value
                mark(key, false)
                if (source === 'constant')
                  set({ source, value: f.default ?? (f.type === 'string' ? '' : null) })
                else if (source === 'output') {
                  const n = sources[0]
                  set({
                    source,
                    node: n.node_id,
                    port: Object.keys(ports(n, resources).exits)[0] ?? '',
                    field: key,
                  })
                } else if (source === 'edge' || source === 'start') set({ source, field: key })
                else set()
              }}
            >
              <option value="">不映射</option>
              <option value="edge">上游出口</option>
              <option value="constant">固定常量 · JSON</option>
              <option value="start">开始节点</option>
              <option value="output" disabled={!sources.length}>
                跨步输出
              </option>
            </select>
            {v?.source === 'constant' && (
              <Constant
                value={v.value}
                set={(value) => set({ source: 'constant', value })}
                invalid={(flag) => mark(key, flag)}
              />
            )}
            {v?.source === 'output' && (
              <>
                <select
                  className={field}
                  value={v.node}
                  onChange={(e) => {
                    const id = e.target.value
                    set({ ...v, node: id, port: Object.keys(ports(find(id), resources).exits)[0] ?? '' })
                  }}
                >
                  {sources.map((n) => (
                    <option key={n.node_id} value={n.node_id}>
                      {label(n)}
                    </option>
                  ))}
                </select>
                <select
                  className={field}
                  value={v.port}
                  onChange={(e) => set({ ...v, port: e.target.value })}
                >
                  {Object.keys(exits).map((p) => (
                    <option key={p}>{p}</option>
                  ))}
                </select>
              </>
            )}
            {v && v.source !== 'constant' && (
              <>
                <select
                  className={field}
                  value={v.field}
                  onChange={(e) => set({ ...v, field: e.target.value })}
                >
                  {!options[v.field] && <option value={v.field}>请选择来源字段</option>}
                  {Object.entries(options).map(([k, s]) => (
                    <option key={k} value={k}>
                      {k} · {fieldLabel(s)}
                    </option>
                  ))}
                </select>
                <input
                  className={field}
                  placeholder="JSON Pointer，例如 /items/0"
                  value={v.pointer ?? ''}
                  onChange={(e) => set({ ...v, pointer: e.target.value })}
                />
              </>
            )}
          </div>
        )
      })}
      <button className={action + ' text-maia-danger'} onClick={remove}>
        <Trash2 size={13} />
        删除连线
      </button>
    </div>
  )
}
