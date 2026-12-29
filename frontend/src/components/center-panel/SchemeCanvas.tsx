import { useEffect, useRef, useState } from 'react'
import { Play, FlaskConical, GripHorizontal, Trash2, Save, Copy } from 'lucide-react'
import { confirmDialog } from '@/components/ui/confirm-dialog'
import { schemeApi } from '@/services/api/scheme'
import { useSchemeStore } from '@/stores/scheme-store'
import {
  fieldLabel,
  label,
  newId,
  ports,
  resourceId,
  type Resource,
  type GraphNode,
  type GraphScheme,
  type Fields,
  type PortRef,
  type Position,
  type GraphEdge,
} from '@/types/graph'
import { action, field, primary } from './management-style'
import { Strings } from './ManagementFields'
import { SchemeRunDialog } from './SchemeRunDialog'
import { PortMappingPanel } from './PortMappingPanel'

function FieldTable({
  fields,
  change,
  invalid,
}: {
  fields: Fields
  change: (fields: Fields) => void
  invalid: (bad: boolean) => void
}) {
  const [raw, setRaw] = useState(() => JSON.stringify(fields, null, 2))
  const [error, setError] = useState('')
  function input(text: string) {
    setRaw(text)
    try {
      const obj = JSON.parse(text)
      if (
        !obj ||
        typeof obj !== 'object' ||
        Array.isArray(obj) ||
        Object.values(obj).some(
          (f) => !f || typeof f !== 'object' || !('type' in f) || typeof f.type !== 'string',
        )
      )
        throw Error('字段需要 type')
      setError('')
      invalid(false)
      change(obj)
    } catch {
      setError('请填写完整字段对象，如 {"title":{"type":"string"}}')
      invalid(true)
    }
  }
  function replace(key: string, name: string, value = fields[key]) {
    if (name !== key && (!name.trim() || Object.hasOwn(fields, name))) return
    input(
      JSON.stringify(
        Object.fromEntries(Object.entries(fields).map(([k, v]) => (k === key ? [name, value] : [k, v]))),
        null,
        2,
      ),
    )
  }
  function addField() {
    let i = 1
    while (Object.hasOwn(fields, 'field_' + i)) i++
    input(JSON.stringify({ ...fields, ['field_' + i]: { type: 'string', required: true } }, null, 2))
  }
  return (
    <div className="space-y-2">
      <strong>字段表</strong>
      {Object.entries(fields).map(([k, f]) => (
        <fieldset key={k} disabled={!!error} className="space-y-1 rounded-md border border-maia-border p-2">
          <div className="flex items-center gap-1">
            <input
              className={field}
              aria-label="字段名"
              defaultValue={k}
              onBlur={(e) => {
                replace(k, e.target.value.trim())
                e.target.value = k
              }}
            />
            <button
              title="删除字段"
              className={action}
              onClick={() => {
                const next = { ...fields }
                delete next[k]
                input(JSON.stringify(next, null, 2))
              }}
            >
              <Trash2 size={13} />
            </button>
          </div>
          <select
            className={field}
            aria-label="字段类型"
            value={f.type}
            onChange={(e) => {
              const type = e.target.value as Fields[string]['type']
              replace(k, k, { type, required: f.required, nullable: f.nullable, description: f.description })
            }}
          >
            {['string', 'integer', 'number', 'boolean', 'object', 'array', 'null'].map((t) => (
              <option key={t}>{t}</option>
            ))}
          </select>
          {f.type === 'string' && (
            <select
              className={field}
              aria-label="文件语义"
              value={f.semantic ?? ''}
              onChange={(e) =>
                replace(k, k, { ...f, semantic: (e.target.value || undefined) as Fields[string]['semantic'] })
              }
            >
              <option value="">普通字符串</option>
              {['file_path', 'image_path', 'audio_path', 'video_path'].map((t) => (
                <option key={t}>{t}</option>
              ))}
            </select>
          )}
          <div className="flex flex-wrap gap-2">
            <label>
              <input
                type="checkbox"
                checked={f.required !== false}
                onChange={(e) => replace(k, k, { ...f, required: e.target.checked })}
              />{' '}
              必填
            </label>
            <label>
              <input
                type="checkbox"
                checked={!!f.nullable}
                onChange={(e) => replace(k, k, { ...f, nullable: e.target.checked })}
              />{' '}
              可空
            </label>
          </div>
        </fieldset>
      ))}
      <button className={action} disabled={!!error} onClick={addField}>
        ＋ 添加字段
      </button>
      <details>
        <summary className="cursor-pointer text-maia-text-muted">高级 JSON · 嵌套字段与默认值</summary>
        <textarea
          className={field + ' font-mono'}
          rows={10}
          value={raw}
          onChange={(e) => input(e.target.value)}
        />
        {error && <p className="text-maia-danger">{error}</p>}
      </details>
    </div>
  )
}

const width = 184
const coords = (n: GraphNode, i: number) =>
  n.position ?? { x: 48 + (i % 3) * 255, y: 96 + Math.floor(i / 3) * 185 }
const names = { start: '开始', end: '结束', agent: '智能体', tool: '工具' }
export function SchemeCanvas({ scheme: s }: { scheme: GraphScheme }) {
  const { edit, dirty, busy, notice, creating, run, report, toggleRow, begin } = useSchemeStore()
  const [resources, setResources] = useState<Resource[]>([])
  const [error, setError] = useState('')
  const [selection, select] = useState(s.nodes.find((n) => n.kind === 'start')?.node_id ?? '')
  const [edgeId, pick] = useState('')
  const [from, connect] = useState<PortRef>()
  const [dialog, setDialog] = useState<'run' | 'debug'>()
  const [invalid, setInvalid] = useState(false)
  const drag = useRef<{ id: string; offset: Position } | null>(null)
  const viewport = useRef<HTMLDivElement>(null)
  useEffect(() => {
    let alive = true
    schemeApi
      .resources()
      .then((r) => {
        if (alive) setResources(r.resources)
      })
      .catch((e) => setError(String(e)))
    return () => {
      alive = false
    }
  }, [])
  const edge = s.edges.find((e) => e.edge_id === edgeId)
  const node = s.nodes.find((n) => n.node_id === selection)
  const items = s.nodes.map((n, i) => ({
    ...coords(n, i),
    n,
    ins: Object.keys(ports(n, resources).entries),
    outs: Object.keys(ports(n, resources).exits),
  }))
  const blocked = busy || invalid
  function show(nid: string, eid = '') {
    if (invalid) return
    select(nid)
    pick(eid)
    connect(undefined)
  }
  function patch(n: GraphNode, changes: Partial<GraphNode>) {
    edit({ nodes: s.nodes.map((v) => (v === n ? ({ ...v, ...changes } as GraphNode) : v)) })
  }
  function add(r: Resource) {
    const id = newId('node')
    let i = 1
    while (s.nodes.some((n) => label(n) === r.id + ' · ' + i)) i++
    let y = 104
    while (
      items.some(
        (p) =>
          Math.abs(p.x - 292) < 205 && Math.abs(p.y - y) < 90 + Math.max(p.ins.length, p.outs.length) * 28,
      )
    )
      y += 160
    const n = {
      node_id: id,
      alias: r.id + ' · ' + i,
      position: { x: 292, y },
      ...(r.kind === 'agent' ? { kind: r.kind, agent_id: r.id } : { kind: r.kind, tool_id: r.id }),
    }
    edit({ nodes: [...s.nodes, n] })
    show(id)
    requestAnimationFrame(() => viewport.current?.scrollTo({ top: y - 75, left: 100, behavior: 'smooth' }))
  }
  function target(to: PortRef) {
    if (blocked) return
    if (!from) {
      show(to.node, s.edges.find((e) => e.to_port.node === to.node && e.to_port.port === to.port)?.edge_id)
      return
    }
    const upstream =
      ports(
        s.nodes.find((n) => n.node_id === from.node),
        resources,
      ).exits[from.port]?.fields ?? {}
    const fields =
      ports(
        s.nodes.find((n) => n.node_id === to.node),
        resources,
      ).entries[to.port]?.fields ?? {}
    const mapping = Object.fromEntries(
      Object.keys(fields)
        .filter((k) => k in upstream)
        .map((k) => [k, { source: 'edge' as const, field: k }]),
    )
    const e = { edge_id: newId('edge'), from_port: from, to_port: to, mapping }
    edit({ edges: [...s.edges, e] })
    show(to.node, e.edge_id)
  }
  function remove(keep: (e: GraphEdge) => boolean, nid?: string) {
    const edges = s.edges.filter(keep)
    const joins = s.joins
      .map((j) => ({ ...j, edge_ids: j.edge_ids.filter((id) => edges.some((e) => e.edge_id === id)) }))
      .filter((j) => j.edge_ids.length >= 2)
    edit({ edges, joins, nodes: s.nodes.filter((n) => n.node_id !== nid) })
    setInvalid(false)
    select('')
    pick('')
    connect(undefined)
  }
  const diagnostics = report?.diagnostics ?? []
  const muted = 'text-maia-text-muted'
  return (
    <div className="@min-[740px]:col-span-2 flex flex-col min-h-[620px] @min-[740px]:min-h-0 min-w-0">
      <div className="flex flex-wrap gap-1.5 items-center p-2 bg-maia-surface border-b border-maia-border">
        <input
          className={field + ' max-w-32'}
          aria-label="方案 ID"
          placeholder="方案 ID"
          disabled={!creating || busy}
          value={s.scheme_id}
          onChange={(e) => edit({ scheme_id: e.target.value })}
        />
        <input
          className={field + ' max-w-40'}
          aria-label="方案名称"
          placeholder="方案名称"
          value={s.name}
          onChange={(e) => edit({ name: e.target.value })}
        />
        <button className={action} disabled={blocked} onClick={() => run('validate')}>
          校验
        </button>
        <button className={primary} disabled={blocked} onClick={() => run('save')}>
          <Save size={13} />
          保存{dirty ? ' *' : ''}
        </button>
        <button className={action} disabled={blocked || dirty} onClick={() => toggleRow(s)}>
          {s.enabled ? '停用' : '启用'}
        </button>
        <button className={action} disabled={blocked || !s.scheme_id} onClick={() => setDialog('debug')}>
          <FlaskConical size={14} />
          调试
        </button>
        <button
          className={primary}
          disabled={blocked || !s.enabled || dirty}
          onClick={() => setDialog('run')}
        >
          <Play size={13} />
          运行
        </button>
        <button className={action} disabled={blocked || dirty} title="复制方案" onClick={() => begin(true)}>
          <Copy size={14} />
        </button>
        <button
          className={action}
          disabled={blocked || s.enabled || creating}
          title="删除方案"
          onClick={async () => {
            if (await confirmDialog({ title: '删除方案 ' + s.scheme_id + '？', danger: true }))
              void run('delete')
          }}
        >
          <Trash2 size={14} />
        </button>
      </div>
      <div className="flex gap-2 items-center flex-wrap px-3 py-2">
        <select
          className={field + ' max-w-48'}
          value=""
          disabled={blocked}
          onChange={(e) => add(resources[Number(e.target.value)])}
        >
          <option value="" disabled>
            ＋ 添加节点 · {resources.length} 项
          </option>
          {resources.map((r, i) => (
            <option key={r.kind + r.id} value={i}>
              {names[r.kind]} · {r.id}
            </option>
          ))}
        </select>
        {from ? (
          <button className={action + ' text-maia-accent'} onClick={() => connect(undefined)}>
            已选 {from.port}，点击入口连线 · 取消
          </button>
        ) : (
          <span className={muted}>拖动标题布局，先点出口再点入口</span>
        )}
        <button className={action + ' ml-auto'} onClick={() => show('')}>
          方案设置
        </button>
      </div>
      {(error || invalid) && <p className="px-3 text-maia-danger">{error || '请先修正右侧 JSON'}</p>}
      {notice && <p className="px-3 text-maia-success">{notice}</p>}
      <div className="flex flex-1 min-h-0 flex-wrap">
        <div
          ref={viewport}
          className="relative flex-1 min-w-[240px] overflow-auto"
          style={{
            backgroundImage: 'radial-gradient(#8796ad40 1px, transparent 1px)',
            backgroundSize: '16px 16px',
          }}
        >
          <div
            className="relative"
            style={{
              width: Math.max(800, ...items.map((p) => p.x + width + 96)),
              height: Math.max(
                480,
                ...items.map((p) => p.y + 150 + 28 * Math.max(p.ins.length, p.outs.length)),
              ),
            }}
          >
            <svg className="absolute inset-0 w-full h-full">
              <defs>
                <marker id="arrow" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto">
                  <path d="M0 0 L6 3 L0 6Z" fill="context-stroke" />
                </marker>
              </defs>
              {s.edges.map((e) => {
                const a = items.find((p) => p.n.node_id === e.from_port.node),
                  b = items.find((p) => p.n.node_id === e.to_port.node)
                if (!a || !b) return null
                const x = a.x + width,
                  y = a.y + 55 + 28 * a.outs.indexOf(e.from_port.port),
                  tx = b.x,
                  ty = b.y + 55 + 28 * b.ins.indexOf(e.to_port.port)
                const mid = (x + tx) / 2,
                  h = Math.min(a.y, b.y) - 22
                const d =
                  tx > x + 30
                    ? `M${x} ${y} C${mid} ${y} ${mid} ${ty} ${tx} ${ty}`
                    : `M${x} ${y} C${x + 62} ${y} ${x + 62} ${h} ${x} ${h} H${tx} C${tx - 45} ${h} ${tx - 45} ${ty} ${tx} ${ty}`
                const diag = diagnostics.find((v) => v.edge_id === e.edge_id)
                return (
                  <g
                    key={e.edge_id}
                    fill="none"
                    className={
                      'cursor-pointer ' +
                      (diag
                        ? diag.severity === 'error'
                          ? 'text-maia-danger'
                          : 'text-maia-warning'
                        : edge === e
                          ? 'text-maia-accent'
                          : muted)
                    }
                    onClick={() => show(b.n.node_id, e.edge_id)}
                  >
                    <title>{diag?.message ?? label(a.n) + ' → ' + label(b.n)}</title>
                    <path d={d} stroke="transparent" strokeWidth={14} />
                    <path
                      d={d}
                      stroke="currentColor"
                      strokeWidth={edge === e ? 3 : 1.7}
                      strokeDasharray={
                        s.joins.some((j) => j.edge_ids.includes(e.edge_id)) ? '6 3' : undefined
                      }
                      markerEnd="url(#arrow)"
                    />
                  </g>
                )
              })}
            </svg>
            {items.map(({ n, x, y, ins, outs }) => {
              const id = n.node_id,
                diag = diagnostics.filter((d) => d.node_id === id)
              return (
                <div
                  key={id}
                  className={
                    'absolute bg-maia-surface border rounded-lg shadow-sm ' +
                    (diag.length
                      ? diag.some((d) => d.severity === 'error')
                        ? 'border-maia-danger'
                        : 'border-maia-warning'
                      : node === n
                        ? 'border-maia-accent ring-2 ring-maia-accent/20'
                        : 'border-maia-border')
                  }
                  style={{ left: x, top: y, width }}
                >
                  <button
                    className="h-10 w-full cursor-grab touch-none flex items-center gap-2 px-2 border-b border-maia-border"
                    onPointerDown={(e) => {
                      if (blocked) return
                      e.currentTarget.setPointerCapture(e.pointerId)
                      drag.current = { id, offset: { x: e.clientX - x, y: e.clientY - y } }
                      show(id)
                    }}
                    onLostPointerCapture={() => {
                      drag.current = null
                    }}
                    onPointerMove={(e) => {
                      const current = drag.current
                      if (current?.id === id)
                        patch(n, {
                          position: {
                            x: Math.max(44, e.clientX - current.offset.x),
                            y: Math.max(40, e.clientY - current.offset.y),
                          },
                        })
                    }}
                    onClick={() => show(id)}
                  >
                    <GripHorizontal size={13} className={muted} />
                    <strong className="truncate flex-1 text-left" title={label(n)}>
                      {label(n)}
                    </strong>
                    <span className="text-[10px] text-maia-accent">{names[n.kind]}</span>
                  </button>
                  <div className="grid grid-cols-2 pb-1">
                    {[ins, outs].map((side, index) => (
                      <div key={index} className="min-w-0">
                        {side.map((port) => {
                          const issue = diag.find((d) => d.port === port)
                          return (
                            <button
                              key={port}
                              title={issue?.message ?? port}
                              className={
                                'h-7 block w-full truncate hover:bg-maia-accent-light ' +
                                (index ? 'text-right ' : 'text-left ') +
                                (issue
                                  ? issue.severity === 'error'
                                    ? 'text-maia-danger'
                                    : 'text-maia-warning'
                                  : from?.node === id && from.port === port
                                    ? 'bg-maia-accent text-white'
                                    : 'text-maia-accent')
                              }
                              onClick={() =>
                                index ? connect({ node: id, port }) : target({ node: id, port })
                              }
                            >
                              {index ? port + ' ●' : '● ' + port}
                            </button>
                          )
                        })}
                      </div>
                    ))}
                  </div>
                </div>
              )
            })}
          </div>
        </div>
        <aside className="w-[min(100%,255px)] overflow-y-auto bg-maia-surface p-3 border-l border-maia-border space-y-3">
          {edge ? (
            <PortMappingPanel
              key={edgeId}
              scheme={s}
              edge={edge}
              resources={resources}
              edit={edit}
              select={pick}
              invalid={setInvalid}
              remove={() => remove((e) => e !== edge)}
            />
          ) : node ? (
            <div className="space-y-3" key={node.node_id}>
              <div className="break-all">
                {names[node.kind]} · {resourceId(node) || node.node_id}
              </div>
              <label>
                节点别名
                <input
                  className={field}
                  value={node.alias}
                  onChange={(e) => patch(node, { alias: e.target.value })}
                />
              </label>
              {'fields' in node ? (
                <FieldTable
                  fields={node.fields}
                  invalid={setInvalid}
                  change={(fields) => patch(node, { fields })}
                />
              ) : (
                <>
                  {Object.entries(ports(node, resources).entries).map(([k, p]) => (
                    <div key={k}>
                      入口 {k}
                      {Object.entries(p.fields ?? {}).map(([name, f]) => (
                        <p key={name} className={muted}>
                          {name} · {fieldLabel(f)}
                        </p>
                      ))}
                    </div>
                  ))}
                  {Object.entries(ports(node, resources).exits).map(([k, p]) => (
                    <div key={k}>
                      出口 {k}
                      {Object.entries(p.fields ?? {}).map(([name, f]) => (
                        <p key={name} className={muted}>
                          {name} · {fieldLabel(f)}
                        </p>
                      ))}
                    </div>
                  ))}
                  <button
                    className={action + ' text-maia-danger'}
                    onClick={() =>
                      remove(
                        (e) => e.from_port.node !== node.node_id && e.to_port.node !== node.node_id,
                        node.node_id,
                      )
                    }
                  >
                    移除节点与连线
                  </button>
                </>
              )}
            </div>
          ) : (
            <>
              <label>
                版本
                <input
                  className={field}
                  value={s.version}
                  onChange={(e) => edit({ version: e.target.value })}
                />
              </label>
              <label>
                总超时（毫秒）
                <input
                  className={field}
                  type="number"
                  min={1}
                  value={s.execution_limits.timeout_ms}
                  onChange={(e) =>
                    edit({ execution_limits: { ...s.execution_limits, timeout_ms: Number(e.target.value) } })
                  }
                />
              </label>
              <Strings
                label="事件触发类型（可选）"
                value={s.trigger_types}
                onChange={(trigger_types) => edit({ trigger_types })}
              />
              <Strings
                label="基础服务依赖"
                value={s.infra_deps}
                onChange={(infra_deps) => edit({ infra_deps })}
              />
            </>
          )}
          <div className="border-t border-maia-border pt-2">
            <strong>连线 · {s.edges.length}</strong>
            {s.edges.map((e) => {
              const text = (ref: PortRef) => {
                const n = s.nodes.find((v) => v.node_id === ref.node)
                return (n ? label(n) : ref.node) + '.' + ref.port
              }
              return (
                <button
                  key={e.edge_id}
                  className={
                    'block text-left w-full py-1.5 break-all hover:text-maia-accent ' +
                    (e === edge ? 'text-maia-accent' : muted)
                  }
                  onClick={() => show(e.to_port.node, e.edge_id)}
                >
                  {text(e.from_port)} → {text(e.to_port)}
                </button>
              )
            })}
          </div>
        </aside>
      </div>
      {report && (
        <div className="max-h-32 overflow-auto border-t border-maia-border p-2 bg-maia-surface">
          <strong>
            {report.valid ? '校验通过' : report.errors.length + ' 项错误'} · {report.warnings.length} 项提示
          </strong>
          {[...report.errors, ...report.warnings].map((msg, i) => {
            const d = diagnostics.find((v) => msg.includes(v.message))
            return (
              <button
                className={
                  'block text-left py-1 ' +
                  (i < report.errors.length ? 'text-maia-danger' : 'text-maia-warning')
                }
                key={i}
                onClick={() => d && show(d.node_id ?? '', d.edge_id ?? '')}
              >
                {msg}
              </button>
            )
          })}
        </div>
      )}
      {dialog && (
        <SchemeRunDialog
          scheme={s}
          resources={resources}
          debug={dialog === 'debug'}
          close={() => setDialog(undefined)}
        />
      )}
    </div>
  )
}
