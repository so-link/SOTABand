import { useEffect, useState, type ReactNode } from 'react'
import {
  Activity,
  Archive,
  ChevronLeft,
  ChevronRight,
  Clock3,
  FileImage,
  Inbox,
  Radio,
  RefreshCw,
  ShieldCheck,
  Square,
} from 'lucide-react'
import { confirmDialog } from '@/components/ui/confirm-dialog'
import { useMissionMonitor } from '@/stores/mission-monitor-store'
import { phases, type MissionRow } from '@/types/mission'
import { action, chip, field } from './management-style'

const tabs = [
  ['audit', '审计时间轴', Activity],
  ['outbox', '补报队列', Archive],
  ['files', '证据产物', FileImage],
] as const
const eventTypes = [
  'mission_created',
  'scheme_matched',
  'authority_changed',
  'rpc_dispatched',
  'policy_allowed',
  'policy_denied',
  'tool_executed',
  'cancel_ack',
  'abort_requested',
  'mission_finished',
  'outbox_enqueued',
  'outbox_delivered',
  'outbox_expired',
  'supervisor_exit',
  'supervisor_restarted',
]
const time = (ms: number) => new Date(ms).toLocaleString('zh-CN', { hour12: false })
const card = 'rounded-lg border border-maia-border bg-maia-surface p-3 space-y-2 break-all'

function tone(value: string) {
  if (['policy_denied', 'REVOKED', 'EXPIRED_HUMAN_REVIEW', 'FAILED', 'TIMED_OUT'].includes(value))
    return 'text-maia-danger'
  if (
    [
      'supervisor_restarted',
      'RETRYING',
      'INTERRUPTED',
      'YIELDED_LOCAL_PRIORITY',
      'HUMAN_REVIEW',
      'INTERRUPTED_AFTER_RESTART',
    ].includes(value)
  )
    return 'text-maia-warning'
  if (['tool_executed', 'LOCAL_HELD', 'DELIVERED', 'COMPLETED', 'policy_allowed'].includes(value))
    return 'text-maia-success'
  if (['authority_changed', 'RUNNING'].includes(value)) return 'text-maia-accent'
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

async function confirmAbort(m: MissionRow) {
  if (
    await confirmDialog({
      title: '确认中止任务？',
      danger: true,
      confirmText: '中止任务',
      description: `${m.scheme_id} · ${m.mission_id} · 授权代次 ${m.authority_epoch}。宿主将撤权并取消在途工作，已发给设备的指令仍需核对。`,
    })
  ) {
    await useMissionMonitor.getState().abort(m)
  }
}

export function TaskMonitorView() {
  const st = useMissionMonitor()
  const { auto, refresh, overview: o, filter, detail, selected } = st
  const [tab, setTab] = useState<(typeof tabs)[number][0]>('audit')
  const [scheme, setScheme] = useState(st.scheme)
  useEffect(() => {
    void refresh()
    if (!auto) return
    const timer = window.setInterval(() => {
      const current = useMissionMonitor.getState()
      if (!document.hidden && !current.busy && !current.aborting) void refresh()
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
          {o?.source === 'onboard' ? '板端运行库' : '个人运行库'}
          {st.updated ? ' · ' + new Date(st.updated).toLocaleTimeString() : ''}
        </span>
        <label className="flex items-center gap-1.5 ml-auto">
          <input
            type="checkbox"
            checked={auto}
            onChange={(e) => useMissionMonitor.setState({ auto: e.target.checked })}
          />
          自动刷新 · 5 秒
        </label>
        <button className={action} disabled={st.busy} onClick={() => void refresh()}>
          <RefreshCw size={14} className={st.busy ? 'animate-spin' : ''} />
          刷新
        </button>
      </header>
      <section className="grid grid-cols-2 @min-[720px]:grid-cols-[1.5fr_1fr_1fr_1fr] gap-4 px-4 py-3 bg-maia-surface border-b border-maia-border">
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <ShieldCheck size={14} />
            控制权 <Tag value={o?.authority.status || 'SUSPENDED'} />
          </div>
          <div className="text-maia-text-secondary">
            代次 {o?.authority.authority_epoch ?? '—'} · 已启用 {o?.enabled_scheme_count ?? 0} 个方案
          </div>
          {(o?.authority.yield_reason || o?.authority.holder_mission_id) && (
            <p className="break-all font-mono text-[11px] text-maia-text-muted">
              {o.authority.yield_reason || o.authority.holder_mission_id}
            </p>
          )}
        </div>
        <Health name="运行宿主" state={o?.host} />
        <Health name="狗端边界" state={o?.boundary} />
        <div className="space-y-2">
          <p className="font-medium">Outbox 补报</p>
          <p>
            待报 <strong>{o?.outbox.pending ?? 0}</strong> · 转人工{' '}
            <strong className="text-maia-warning">{o?.outbox.expired ?? 0}</strong>
          </p>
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
          宿主离线 · 仅显示已落盘的状态，无法中止任务
        </div>
      )}
      {o?.host.alive && !o.can_abort && (
        <div className="px-4 py-2 text-maia-warning">只读监控 · 中止任务需超级用户登录并配置板端运维令牌</div>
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
                key={m.mission_id}
                className={`rounded-lg border p-2.5 ${m.mission_id === selected ? 'border-maia-accent/60 bg-maia-accent-light' : 'border-transparent hover:bg-maia-sidebar-hover'}`}
              >
                <button
                  className="w-full text-left space-y-2"
                  onClick={() => filter({ selected: m.mission_id })}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="break-all">{m.scheme_id}</strong>
                    <span className="text-maia-text-muted">{m.trigger_type}</span>
                  </div>
                  <p className="truncate text-maia-text-muted font-mono">{m.mission_id}</p>
                  <div className="flex gap-1 flex-wrap">
                    <span className={chip}>
                      {m.holding && o?.host.alive ? '持权 · ' : ''}代次 {m.authority_epoch}
                    </span>
                    <Tag value={m.phase} />
                    <Tag value={m.sync_status} />
                  </div>
                  {m.phase === 'RUNNING' &&
                    o?.host.alive &&
                    o.active_mission?.mission_id === m.mission_id && <Remaining deadline={m.deadline_ms} />}
                </button>
                {m.phase === 'RUNNING' && (
                  <button
                    disabled={
                      st.aborting ||
                      !o?.can_abort ||
                      o.active_mission?.mission_id !== m.mission_id ||
                      o.active_mission.authority_epoch !== m.authority_epoch
                    }
                    className={action + ' text-maia-danger mt-1'}
                    onClick={() => void confirmAbort(m)}
                  >
                    <Square size={12} />
                    中止任务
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
            <Empty>{st.busy ? '正在读取运行库' : '选择一条任务查看审计与证据'}</Empty>
          ) : (
            <>
              <div className="p-4 space-y-2">
                <div className="flex items-center flex-wrap gap-2">
                  <strong className="text-sm break-all">{detail.mission.mission_id}</strong>
                  <Tag value={detail.mission.phase} />
                </div>
                <p className="break-all text-maia-text-secondary">
                  预警 {detail.mission.alert_id} · 复审 {detail.mission.review_count} 次 ·{' '}
                  {detail.mission.disposition || '尚未处置'}
                </p>
                <div className="flex gap-1 items-center text-maia-text-muted">
                  <Clock3 size={13} />
                  截止 {time(detail.mission.deadline_ms)}
                </div>
              </div>
              <div className="sticky top-0 z-10 flex items-center overflow-auto bg-maia-bg border-b border-maia-border px-3">
                {tabs.map(([id, title, Icon]) => (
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
                    {id === 'outbox'
                      ? ' · ' + detail.outbox.length
                      : id === 'files'
                        ? ' · ' + detail.artifacts.length
                        : ''}
                  </button>
                ))}
              </div>
              <div className="space-y-3 p-4">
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
                {tab === 'outbox' &&
                  (!detail.outbox.length ? (
                    <Empty>暂无补报记录</Empty>
                  ) : (
                    detail.outbox.map((r) => (
                      <article key={r.outbox_id} className={card}>
                        <div className="flex flex-wrap items-center gap-2">
                          <Tag value={r.status} />
                          {r.kind} · {r.target}
                        </div>
                        <p className="font-mono">{r.idempotency_key}</p>
                        <p className="text-maia-text-secondary">
                          已尝试 {r.attempt_count} 次 · TTL {r.ttl_ms} ms · 到期{' '}
                          {time(r.created_ms + r.ttl_ms)}
                        </p>
                      </article>
                    ))
                  ))}
                {tab === 'files' &&
                  (!detail.artifacts.length ? (
                    <Empty>暂无证据产物</Empty>
                  ) : (
                    detail.artifacts.map((f) => (
                      <article key={f.file_id} className={card}>
                        <div className="flex flex-wrap items-center gap-2">
                          <strong>{f.file_name}</strong>
                          {f.media_type}
                          <Tag value={f.upload_state} />
                        </div>
                        <p>文件 ID · {f.file_id}</p>
                        <p className="font-mono text-maia-text-muted">SHA-256 · {f.sha256}</p>
                        <p>质量 · {JSON.stringify(f.quality)}</p>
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
