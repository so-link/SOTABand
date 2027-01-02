import { GraphRunView } from './GraphRunView'
import { useEffect, useState, type ReactNode } from 'react'
import {
  Activity,
  Archive,
  ChevronLeft,
  ChevronRight,
  Clock3,
  FileText,
  Inbox,
  Radio,
  RefreshCw,
  Square,
} from 'lucide-react'
import { confirmDialog } from '@/components/ui/confirm-dialog'
import { useRunMonitor } from '@/stores/run-monitor-store'
import { phases, type RunRow } from '@/types/run'
import { action, chip, field } from './management-style'

const tabs = [
  ['graph', '图与结果', Radio],
  ['audit', '审计时间轴', Activity],
  ['operations', '工具调用', Archive],
  ['files', '产物', FileText],
] as const
const eventTypes = [
  ...phases.map(p => 'run_' + p.toLowerCase()),
  'rpc_dispatched', 'publish_queued', 'tool_rejected', 'tool_result', 'api_denied',
  'runtime_call', 'instance_isolated', 'supervisor_exit', 'supervisor_restarted', 'run_reset',
]
const time = (ms: number) => new Date(ms).toLocaleString('zh-CN', { hour12: false })
const card = 'rounded-lg border border-maia-border bg-maia-surface p-3 space-y-2 break-all'

function tone(value: string) {
  if (['FAILED', 'TIMED_OUT', 'failed', 'rejected', 'tool_rejected'].includes(value)) return 'text-maia-danger'
  if (['unknown', 'INTERRUPTED', 'CANCELLING'].includes(value)) return 'text-maia-warning'
  if (['COMPLETED', 'succeeded'].includes(value)) return 'text-maia-success'
  if (value === 'RUNNING') return 'text-maia-accent'
  return 'text-maia-text-secondary'
}

function Tag({ value }: { value: string }) {
  return <span className={chip + ' ' + tone(value)}>{value}</span>
}

function Health({ name, state }: { name: string; state?: { alive: boolean; ready: boolean } }) {
  return (
    <div className="space-y-2">
      <p className="font-medium">{name}</p>
      <div className="flex gap-3 text-maia-text-secondary">
        {(['alive', 'ready'] as const).map((k) => (
          <span key={k} className="inline-flex items-center gap-1">
            <span
              className={'size-2 rounded-full ' + (state?.[k] ? 'bg-maia-success' : 'bg-maia-text-muted/40')}
            />
            {k === 'alive' ? (state?.alive ? '存活' : '离线') : state?.ready ? '就绪' : '未就绪'}
          </span>
        ))}
      </div>
    </div>
  )
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="p-8 flex flex-col items-center justify-center text-center text-maia-text-muted gap-3">
      <Inbox size={26} />
      {children}
    </div>
  )
}

function Remaining({ deadline }: { deadline: number }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const seconds = Math.ceil((deadline - now) / 1000)
  return (
    <span className={seconds < 10 ? 'text-maia-warning' : 'text-maia-text-muted'}>
      {seconds > 0 ? '剩余 ' + seconds + ' 秒' : '已到期，等待宿主确认'}
    </span>
  )
}

function Pages({ page, more, change }: { page: number; more: boolean; change: (n: number) => void }) {
  return (
    <div className="flex items-center justify-center gap-2 text-maia-text-secondary">
      <button className={action} title="上一页" disabled={page <= 1} onClick={() => change(page - 1)}>
        <ChevronLeft size={14} />
      </button>
      第 {page} 页
      <button className={action} title="下一页" disabled={!more} onClick={() => change(page + 1)}>
        <ChevronRight size={14} />
      </button>
    </div>
  )
}

async function confirmCancel(m: RunRow) {
  if (
    await confirmDialog({
      title: '确认取消任务？',
      danger: true,
      confirmText: '取消任务',
      description: `${m.scheme_id} · ${m.run_id}。停止后续派发并取消在途工作，已派发的操作仍需核对。`,
    })
  ) {
    await useRunMonitor.getState().cancel(m)
  }
}

export function TaskMonitorView() {
  const st = useRunMonitor()
  const { auto, refresh, overview: o, filter, detail, selected } = st
  const [requestedTab, setTab] = useState<(typeof tabs)[number][0]>('audit')
  const hasGraph = Boolean(detail?.run.metadata?.graph)
  const tab = !hasGraph && requestedTab === 'graph' ? 'audit' : requestedTab

  const [scheme, setScheme] = useState(st.scheme)
  useEffect(() => {
    void refresh()
    if (!auto) return
    const timer = window.setInterval(() => {
      const current = useRunMonitor.getState()
      if (!document.hidden && !current.busy && !current.cancelling) void refresh()
    }, 5000)
    return () => window.clearInterval(timer)
  }, [auto, refresh])
  return (
    <div
      data-testid="task-monitor-view"
      className="@container flex flex-col h-full bg-maia-bg text-xs text-maia-text overflow-auto"
    >
      <header className="flex flex-wrap items-center gap-3 bg-maia-surface border-b border-maia-border px-4 py-2">
        <Radio size={16} className="text-maia-accent" />
        <strong className="text-sm">任务监控</strong>
        <span className="text-maia-text-muted">
          {o?.source === 'onboard' ? '宿主运行库' : '个人运行库'}
          {st.updated ? ' · ' + new Date(st.updated).toLocaleTimeString() : ''}
        </span>
        <label className="flex items-center gap-1.5 ml-auto">
          <input
            type="checkbox"
            checked={auto}
            onChange={(e) => useRunMonitor.setState({ auto: e.target.checked })}
          />
          自动刷新 · 5 秒
        </label>
        <button className={action} disabled={st.busy} onClick={() => void refresh()}>
          <RefreshCw size={14} className={st.busy ? 'animate-spin' : ''} />
          刷新
        </button>
      </header>
      <section className="grid grid-cols-2 @min-[720px]:grid-cols-[1.5fr_1fr_1fr_1fr] gap-4 px-4 py-3 bg-maia-surface border-b border-maia-border">
        <Health name="运行宿主" state={o?.host} />
        <div className="space-y-2">
          <p>已就绪服务 {o?.services.filter(s => s.ready).length ?? 0} / {o?.services.length ?? 0}</p>
          {o?.services.map(s => <p key={s.service_id} className="break-all">{s.service_id} · {s.ready ? '就绪' : '未就绪'}</p>)}
        </div>
        <p>启用方案 {o?.enabled_scheme_count ?? 0}</p>
        <div className="space-y-2">
          <p>活跃任务 {o?.active_runs.length ?? 0} / {o?.max_active_runs ?? '—'}</p>
          {o?.active_runs.map(r => <p className="break-all" key={r.run_id}>{r.run_id} · {r.phase}</p>)}
        </div>
      </section>
      {st.error && (
        <div role="alert" className="p-3 bg-maia-danger-bg text-maia-danger">
          {st.error}
        </div>
      )}
      {st.message && (
        <div role="status" className="p-3 bg-maia-accent-light text-maia-text">
          {st.message}
        </div>
      )}
      {!o?.host.alive && !st.busy && (
        <div className="px-4 py-2 text-maia-text-muted border-b border-maia-border">
          {o?.source === 'workbench' ? '工作台宿主将在首次运行时启动' : '宿主离线 · 仅显示已落盘的状态，无法取消任务'}
        </div>
      )}
      {o?.source === "onboard" && o.host.alive && !o.can_cancel && (
        <div className="px-4 py-2 text-maia-warning">只读监控 · 取消任务需超级用户登录并配置宿主运维令牌</div>
      )}
      <div className="grid min-h-[360px] flex-1 grid-cols-1 @min-[630px]:grid-cols-[minmax(230px,35%)_1fr]">
        <aside className="flex flex-col min-h-0 bg-maia-sidebar border-r border-maia-border">
          <div className="space-y-2 border-b border-maia-border p-3">
            <div className="flex items-center gap-2">
              <strong>任务记录 · {st.total}</strong>
              <select
                aria-label="执行阶段"
                className={field + ' ml-auto !w-32'}
                value={st.phase}
                onChange={(e) => filter({ phase: e.target.value })}
              >
                <option value="">全部阶段</option>
                {phases.map((p) => (
                  <option key={p}>{p}</option>
                ))}
              </select>
            </div>
            <form
              className="flex items-center gap-1"
              onSubmit={(e) => {
                e.preventDefault()
                filter({ scheme: scheme.trim() })
              }}
            >
              <input
                className={field}
                type="search"
                aria-label="方案 ID"
                placeholder="按方案 ID 筛选"
                value={scheme}
                onChange={(e) => {
                  setScheme(e.target.value)
                  if (!e.target.value) filter({ scheme: '' })
                }}
              />
              <button className={action}>筛选</button>
            </form>
          </div>
          <div className="flex-1 min-h-0 overflow-y-auto p-2 space-y-1">
            {!st.rows.length && !st.busy && <Empty>暂无匹配任务</Empty>}
            {st.rows.map((m) => (
              <div
                key={m.run_id}
                className={`rounded-lg border p-2.5 ${m.run_id === selected ? 'border-maia-accent/60 bg-maia-accent-light' : 'border-transparent hover:bg-maia-sidebar-hover'}`}
              >
                <button
                  className="w-full text-left space-y-2"
                  onClick={() => filter({ selected: m.run_id })}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="break-all">{m.scheme_id}</strong>
                    <span className="text-maia-text-muted">{m.trigger_type}</span>
                  </div>
                  <p className="truncate text-maia-text-muted font-mono">{m.run_id}</p>
                  <div className="flex gap-1 flex-wrap">
                    <Tag value={m.phase} />
                    <span>{time(m.created_ms)}</span>
                  </div>
                  {m.phase === 'RUNNING' &&
                    o?.host.alive &&
                    o.active_runs.some(r => r.run_id === m.run_id) && <Remaining deadline={m.deadline_ms} />}
                </button>
                {['CREATED', 'RUNNING'].includes(m.phase) && (
                  <button
                    disabled={
                      st.cancelling ||
                      !(o?.can_cancel || o?.can_stop) ||
                      !o.active_runs.some(r => r.run_id === m.run_id)
                    }
                    className={action + ' text-maia-danger mt-1'}
                    onClick={() => void confirmCancel(m)}
                  >
                    <Square size={12} />
                    取消任务
                  </button>
                )}
              </div>
            ))}
          </div>
          {(st.page > 1 || st.total > st.pageSize) && (
            <Pages
              page={st.page}
              more={st.page * st.pageSize < st.total}
              change={(page) => filter({ page })}
            />
          )}
        </aside>
        <section className="min-w-0 overflow-y-auto">
          {!detail ? (
            <Empty>{st.busy ? '正在读取运行库' : '选择一条任务查看审计与产物'}</Empty>
          ) : (
            <>
              <div className="p-4 space-y-2">
                <div className="flex items-center flex-wrap gap-2">
                  <strong className="text-sm break-all">{detail.run.run_id}</strong>
                  <Tag value={detail.run.phase} />
                </div>
                <p className="break-all text-maia-text-secondary">
                  {detail.run.trigger_source} · {detail.run.initiator} · {detail.run.trigger_id}
                </p>
                <p className="whitespace-pre-wrap break-all">
                  {detail.run.termination_reason || detail.run.result_summary || '暂无结果摘要'}
                </p>
                <div className="flex gap-1 items-center text-maia-text-muted">
                  <Clock3 size={13} />
                  截止 {time(detail.run.deadline_ms)}
                </div>
              </div>
              <div className="sticky top-0 z-10 flex items-center overflow-auto bg-maia-bg border-b border-maia-border px-3">
                {tabs.filter(([id]) => id !== 'graph' || hasGraph).map(([id, title, Icon]) => (
                  <button
                    key={id}
                    onClick={() => setTab(id)}
                    className={
                      action +
                      ' !rounded-none border-b-2 !py-2 ' +
                      (tab === id ? 'border-maia-accent text-maia-accent' : 'border-transparent')
                    }
                  >
                    <Icon size={14} />
                    {title}
                    {id === 'operations'
                      ? ' · ' + detail.operations.length
                      : id === 'files'
                        ? ' · ' + detail.artifacts.length
                        : ''}
                  </button>
                ))}
              </div>
              <div className="space-y-3 p-4">
                {tab === 'graph' && <GraphRunView key={selected} runId={selected} canStop={o?.source === 'workbench' && !!o.can_stop} />}
                {tab === 'audit' && (
                  <>
                    <select
                      className={field}
                      aria-label="事件类型"
                      value={st.eventType}
                      onChange={(e) => filter({ eventType: e.target.value })}
                    >
                      <option value="">全部事件 · 最新在前</option>
                      {eventTypes.map((t) => (
                        <option key={t}>{t}</option>
                      ))}
                    </select>
                    {!st.events.length && <Empty>暂无审计事件</Empty>}
                    {st.events.map((e) => (
                      <div className="relative ml-1 border-l border-maia-border pl-4" key={e.id}>
                        <span
                          className={
                            'absolute top-1 -left-1 size-2 rounded-full bg-current ' + tone(e.event_type)
                          }
                        />
                        <div className="flex flex-wrap items-center gap-2">
                          <Tag value={e.event_type} />
                          <span>{e.source === 'host' ? '宿主记录' : '智能体自报'} · {e.actor}</span>
                          <span className="text-maia-text-muted">{time(e.at_ms)}</span>
                        </div>
                        <pre className="mt-2 whitespace-pre-wrap break-all text-[11px] text-maia-text-secondary">
                          {JSON.stringify(e.details, null, 2)}
                        </pre>
                      </div>
                    ))}
                    {(st.more || st.auditPage > 1) && (
                      <Pages
                        page={st.auditPage}
                        more={st.more}
                        change={(auditPage) => filter({ auditPage })}
                      />
                    )}
                  </>
                )}
                {tab === 'operations' &&
                  (!detail.operations.length ? (
                    <Empty>暂无工具调用</Empty>
                  ) : (
                    detail.operations.map((r) => (
                      <article key={r.operation_id} className={card} data-testid="run-operation">
                        <div className="flex flex-wrap items-center gap-2">
                          <strong>{r.tool_id}</strong>
                          <Tag value={r.status} />
                          {r.status === 'unknown' && <strong className="text-maia-warning">结果未知</strong>}
                          {r.code}
                        </div>
                        <p>{r.actor} · {r.dispatch_state} · {time(r.updated_ms)}</p>
                        <p>操作 ID · {r.operation_id}</p>
                        <p>请求 ID · {r.request_id}</p>
                        <p className="font-mono text-maia-text-muted">参数摘要 · {r.params_digest}</p>
                      </article>
                    ))
                  ))}
                {tab === 'files' &&
                  (!detail.artifacts.length ? (
                    <Empty>暂无产物</Empty>
                  ) : (
                    detail.artifacts.map((f) => (
                      <article key={f.artifact_id} className={card} data-testid="run-artifact">
                        <div className="flex flex-wrap items-center gap-2">
                          <strong>{f.name}</strong>
                          {f.media_type}
                        </div>
                        <p>产物 ID · {f.artifact_id}</p>
                        <p className="font-mono text-maia-text-muted">SHA-256 · {f.sha256}</p>
                        <p>元数据 · {JSON.stringify(f.metadata)}</p>
                      </article>
                    ))
                  ))}
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  )
}
