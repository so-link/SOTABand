import { useEffect, useState } from 'react'
import { Square, ChevronRight } from 'lucide-react'
import { runApi } from '@/services/api/run'
import { label, type GraphResult, type GraphTrace } from '@/types/graph'
import { action, chip } from './management-style'

const active = (phase?: string) => ['CREATED', 'RUNNING', 'CANCELLING'].includes(phase ?? '')
const tones: Record<string, string> = {
  succeeded: 'text-maia-success',
  running: 'text-maia-accent',
  failed: 'text-maia-danger',
  cancelled: 'text-maia-warning',
}
function Data({ value }: { value: unknown }) {
  return (
    <pre className="max-h-72 overflow-auto rounded-md bg-maia-bg p-2 text-[11px] whitespace-pre-wrap break-all">
      {JSON.stringify(value, null, 2)}
    </pre>
  )
}

export function GraphRunView({ runId, canStop = true }: { runId: string; canStop?: boolean }) {
  const [trace, setTrace] = useState<GraphTrace>()
  const [result, setResult] = useState<GraphResult>()
  const [selected, setSelected] = useState('')
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    let disposed = false
    let timer: number
    async function poll() {
      try {
        const g = await runApi.graph(runId)
        if (disposed) return
        setTrace(g)
        if (active(g.phase)) timer = window.setTimeout(poll, 1000)
        else {
          const r = await runApi.result(runId)
          if (!disposed) setResult(r)
        }
      } catch (e) {
        if (!disposed) setError(String(e))
      }
    }
    void poll()
    return () => {
      disposed = true
      window.clearTimeout(timer)
    }
  }, [runId, retry])
  const rows = trace?.activations ?? []
  const focus = rows.find((a) => a.activation_id === selected) ?? rows.at(-1)
  async function stop() {
    try {
      const ack = await runApi.stop(runId)
      if (!ack.accepted) setError(ack.code ?? '停止失败')
    } catch (e) {
      setError(String(e))
    }
  }
  return (
    <section className="space-y-3 text-xs min-w-0">
      <div className="flex items-center gap-2 flex-wrap">
        <strong className="break-all">{runId}</strong>
        <span className={chip}>{trace?.phase ?? '读取中'}</span>
        {canStop && active(trace?.phase) && trace?.phase !== 'CANCELLING' && (
          <button className={action + ' text-maia-danger ml-auto'} onClick={stop}>
            <Square size={12} />
            停止任务
          </button>
        )}
      </div>
      {error && (
        <div role="alert" className="text-maia-danger">
          {error}
          <button
            className={action}
            onClick={() => {
              setError('')
              setRetry((x) => x + 1)
            }}
          >
            重试
          </button>
        </div>
      )}
      {trace && (
        <>
          <div className="flex flex-wrap gap-1.5">
            {trace.graph.nodes.map((n) => {
              const last = rows.findLast((r) => r.node_id === n.node_id)
              return (
                <button
                  key={n.node_id}
                  className={chip + ' ' + (tones[last?.status ?? ''] ?? 'text-maia-text-muted')}
                  disabled={!last}
                  onClick={() => setSelected(last!.activation_id)}
                >
                  {label(n)} · {last?.status ?? (trace.omitted ? '无近期记录' : '等待')}
                </button>
              )
            })}
          </div>
          <details>
            <summary className="cursor-pointer text-maia-text-secondary">
              运行时图快照 · {trace.graph.edges.length} 条连线 · {trace.graph.joins.length} 组拼盘
            </summary>
            <Data value={trace.graph} />
          </details>
          <div className="flex items-center gap-2">
            激活轨迹 · {trace.total} 次 {trace.omitted > 0 && <span>已省略最早 {trace.omitted} 次</span>}
          </div>
          <div className="grid gap-2 grid-cols-[repeat(auto-fit,minmax(min(240px,100%),1fr))]">
            <div className="max-h-72 overflow-y-auto rounded-md border border-maia-border">
              {rows.map((a) => (
                <button
                  key={a.activation_id}
                  onClick={() => setSelected(a.activation_id)}
                  className={
                    'w-full px-2 py-2 text-left flex items-center gap-2 border-b border-maia-border hover:bg-maia-sidebar-hover ' +
                    (focus === a ? 'bg-maia-accent-light' : '')
                  }
                >
                  <span className="text-maia-text-muted">{a.activation_id}</span>
                  <span className="flex-1 min-w-0 break-all">
                    {a.alias} · {a.entry_port || '开始'}
                    <br />
                    {new Date(a.started_ms).toLocaleTimeString()}{' '}
                    {a.finished_ms != null && ' · ' + (a.finished_ms - a.started_ms) + ' ms'}
                  </span>
                  <span className={tones[a.status]}>{a.status}</span>
                  <ChevronRight size={12} />
                </button>
              ))}
            </div>
            {focus && (
              <div className="space-y-1 min-w-0">
                <strong>{focus.activation_id} · 输入</strong>
                <Data value={focus.inputs} />
                <strong>出口 {focus.selected_exits.join(' · ')}</strong>
                <Data value={focus.outputs} />
                {focus.error && <Data value={focus.error} />}
              </div>
            )}
          </div>
        </>
      )}
      {result && (
        <div className="space-y-2">
          <strong>结束节点 · 完整 JSON</strong>
          {result.termination_reason && (
            <p className="text-maia-danger whitespace-pre-wrap">
              {result.termination_reason} {result.result_summary}
            </p>
          )}
          <Data value={result.result} />
        </div>
      )}
    </section>
  )
}
