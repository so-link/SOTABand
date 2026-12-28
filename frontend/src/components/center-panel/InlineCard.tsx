import { useState, useEffect } from 'react'
import { Lightbulb } from 'lucide-react'
import type { InlineCard as InlineCardType } from '@/types/chat'
import { Card, CardHeader, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { useUIStore, type ActiveView } from '@/stores/ui-store'
import { useToolEditorStore } from '@/stores/tool-editor-store'
import { useChatStore } from '@/stores/chat-store'
import { useWorkspaceToolStore } from '@/stores/workspace-tool-store'
import { useAuthStore } from '@/stores/auth-store'
import { fileUrl } from '@/types/workspace'
import { cn } from '@/lib/utils'
import { authedUrl } from '@/services/api/auth'
import {
  Database,
  Wrench,
  CheckCircle2,
  XCircle,
  ArrowRight,
  FileCode,
  GitBranch,
  Activity,
  Volume2,
  Download,
  Layers,
  ShieldAlert,
  Timer,
} from 'lucide-react'

interface InlineCardProps {
  card: InlineCardType
  /** 平台确认卡回写状态需要定位所属消息；非对话场景（Agent 详情页）可不传 */
  messageId?: string
}

export function InlineCard({ card, messageId }: InlineCardProps) {
  const { type, title, summary, data } = card
  const setActiveView = useUIStore((s) => s.setActiveView)

  switch (type) {
    case 'data-preview':
      return <DataPreviewCard title={title} summary={summary} data={data} />
    case 'tool-match':
      return <ToolMatchCard title={title} summary={summary} data={data} />
    case 'tool-confirm':
      return <ToolConfirmCard cardId={card.id} title={title} summary={summary} data={data} messageId={messageId} />
    case 'mode-selection':
      return <ModeSelectionCard cardId={card.id} title={title} summary={summary} data={data} messageId={messageId} />
    case 'code-review':
      return <CodeReviewCard title={title} summary={summary} data={data} setActiveView={setActiveView} />
    case 'execution-progress':
      return <ExecutionProgressCard title={title} summary={summary} data={data} />
    case 'result-summary':
      return <ResultSummaryCard title={title} summary={summary} data={data} />
    case 'orchestration-preview':
      return <OrchestrationPreviewCard title={title} summary={summary} data={data} setActiveView={setActiveView} />
    case 'create-tool':
      return <CreateToolCard title={title} summary={summary} data={data} />
    case 'add-workspace-tool':
      return <AddWorkspaceToolCard title={title} summary={summary} data={data} />
    case 'platform-confirm':
      return <PlatformConfirmCard cardId={card.id} title={title} summary={summary} data={data} messageId={messageId} />
    case 'platform-result':
      return <PlatformResultCard title={title} summary={summary} data={data} />
    case 'task-progress':
      return <TaskProgressCard title={title} summary={summary} data={data} cardId={card.id} />
    default:
      // 未知类型退化成通用结果卡：工具自报的 card_type 不在上面这组闭集里时，
      // 直接 return null 会让整张结果卡在对话里消失，用户连「执行完成」都看不到。
      // 通用卡能渲染 message + 原始数据 + image/table/file，信息不丢。
      return <ResultSummaryCard title={title} summary={summary} data={data} />
  }
}

// ---- Data Preview Card ----

function DataPreviewCard({ title, summary, data }: { title: string; summary: string; data: Record<string, unknown> }) {
  return (
    <Card className="border-maia-card-blue bg-maia-card-blue">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Database className="h-4 w-4 text-blue-500" />
          <span className="text-[13px] font-medium">{title}</span>
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        <div className="grid grid-cols-3 gap-2">
          {Object.entries(data).map(([key, value]) => (
            <div key={key} className="text-center">
              <div className="text-[13px] font-semibold text-maia-text">{String(value)}</div>
              <div className="text-[12px] text-maia-text-muted">{key}</div>
            </div>
          ))}
        </div>
        <Button variant="ghost" size="sm" className="mt-2 text-[13px]">
          展开预览 <ArrowRight className="h-3 w-3" />
        </Button>
      </CardBody>
    </Card>
  )
}

// ---- Tool Match Card ----

function ToolMatchCard({
  title, summary, data,
}: { title: string; summary: string; data: Record<string, unknown> }) {
  const tools = (data.tools as Array<{ name: string; version: string; match: number; isLocal: boolean; status: string }>) || []

  return (
    <Card className="border-maia-card-green bg-maia-card-green">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Wrench className="h-4 w-4 text-emerald-500" />
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant="success">{summary}</Badge>
        </div>
      </CardHeader>
      <CardBody>
        <div className="space-y-2">
          {tools.map((tool, i) => (
            <div key={i} className="flex items-center gap-2 p-2 rounded bg-maia-surface border border-maia-border-light">
              <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="text-[13px] font-medium truncate">{tool.name}</span>
                  <span className="text-[12px] text-maia-text-muted">v{tool.version}</span>
                  {tool.isLocal && <Badge variant="accent" className="text-[11px]">⭐本地工具</Badge>}
                </div>
              </div>
              <Badge variant="default">{tool.match}% 匹配</Badge>
            </div>
          ))}
        </div>
        {data.suggestion ? (
          <p className="flex items-start gap-1.5 text-[13px] text-maia-text-secondary mt-2">
            <Lightbulb className="h-3.5 w-3.5 shrink-0 mt-0.5 text-maia-accent" />
            <span>{String(data.suggestion)}</span>
          </p>
        ) : null}
        <div className="flex gap-2 mt-3">
          <Button size="sm" className="text-[13px]">直接执行</Button>
          <Button variant="outline" size="sm" className="text-[13px]">查看详情</Button>
        </div>
      </CardBody>
    </Card>
  )
}

// ---- Orchestration Preview Card ----

function OrchestrationPreviewCard({
  title, summary, data,
  setActiveView,
}: { title: string; summary: string; data: Record<string, unknown>; setActiveView: (v: ActiveView) => void }) {
  return (
    <Card className="border-maia-card-purple bg-maia-card-purple">
      <CardHeader>
        <div className="flex items-center gap-2">
          <GitBranch className="h-4 w-4 text-maia-accent" />
          <span className="text-[13px] font-medium">{title}</span>
        </div>
      </CardHeader>
      <CardBody>
        <div className="flex items-center gap-4 mb-3">
          <div className="text-center">
            <div className="text-[13px] font-semibold text-maia-accent">{String(data.agentCount)}</div>
            <div className="text-[12px] text-maia-text-muted">Agent</div>
          </div>
          <div className="text-center">
            <div className="text-[13px] font-semibold text-maia-accent">{String(data.parallelBranches)}</div>
            <div className="text-[12px] text-maia-text-muted">并行分支</div>
          </div>
          <div className="text-center">
            <div className="text-[13px] font-semibold text-maia-accent">{String(data.estimatedTime)}</div>
            <div className="text-[12px] text-maia-text-muted">预计耗时</div>
          </div>
        </div>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        <Button
          size="sm"
          className="text-[13px]"
          onClick={() => setActiveView('orchestration')}
        >
          在编排编辑器中打开 <ArrowRight className="h-3 w-3" />
        </Button>
      </CardBody>
    </Card>
  )
}

// ---- Code Review Card (simplified) ----

function CodeReviewCard({
  title, summary,
  setActiveView,
}: { title: string; summary: string; data?: Record<string, unknown>; setActiveView: (v: ActiveView) => void }) {
  return (
    <Card className="border-maia-card-amber bg-maia-card-amber">
      <CardHeader>
        <div className="flex items-center gap-2">
          <FileCode className="h-4 w-4 text-amber-500" />
          <span className="text-[13px] font-medium">{title}</span>
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        <div className="flex gap-2">
          <Button
            size="sm"
            className="text-[13px]"
            onClick={() => setActiveView('code-review')}
          >
            在代码核验视图中打开
          </Button>
          <Button variant="outline" size="sm" className="text-[13px] text-emerald-600">
            批准并注册
          </Button>
        </div>
      </CardBody>
    </Card>
  )
}

// ---- Execution Progress Card ----

function ExecutionProgressCard({ title, summary }: { title: string; summary: string; data?: Record<string, unknown> }) {
  return (
    <Card className="border-maia-border">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Activity className="h-4 w-4 text-blue-500 animate-pulse" />
          <span className="text-[13px] font-medium">{title}</span>
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary">{summary}</p>
        <div className="mt-2 h-1.5 bg-maia-border rounded-full overflow-hidden">
          <div className="h-full bg-maia-accent rounded-full animate-pulse" style={{ width: '60%' }} />
        </div>
      </CardBody>
    </Card>
  )
}

// ---- Task Progress Card（长任务队列，/api/task-jobs）----

type LongTaskState = {
  id: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  progress: number
  message?: string
  phase?: string
  log_path?: string
  return_code?: number | null
  metadata?: Record<string, unknown>
  log_tail?: string
  progress_detail?: { label: string; value: number | string }[]
  progress_batch?: { done: number; total: number; label: string }
}

const TASK_STATUS_LABEL: Record<LongTaskState['status'], string> = {
  queued: '排队中',
  running: '运行中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

/**
 * 长任务进度卡片。
 *
 * 后端为 `/api/task-jobs/*`（core.task 的独立 worker 子进程），
 * 与 `/api/task/*` 的 Agent 执行历史是两套语义，不要混用。
 */
function TaskProgressCard({ title, summary, data, cardId }: {
  title: string; summary: string; data: Record<string, unknown>; cardId?: string
}) {
  const initialTask = data.task as LongTaskState | undefined
  const taskId = String(data.task_id || initialTask?.id || '')
  const [task, setTask] = useState<LongTaskState | null>(initialTask || null)
  const [pollError, setPollError] = useState('')
  const [showLog, setShowLog] = useState(false)

  useEffect(() => {
    if (!taskId) return
    let cancelled = false
    let timer: number | undefined
    const poll = async () => {
      try {
        const res = await fetch(authedUrl(`/api/task-jobs/${encodeURIComponent(taskId)}`))
        if (cancelled) return
        if (!res.ok) throw new Error(`任务状态获取失败 (${res.status})`)
        const payload = await res.json()
        const next = payload.task as LongTaskState
        setTask(next)
        setPollError('')
        if (next.status === 'queued' || next.status === 'running') {
          timer = window.setTimeout(poll, 1500)
        }
      } catch (error) {
        if (cancelled) return
        setPollError(error instanceof Error ? error.message : String(error))
        timer = window.setTimeout(poll, 3000)
      }
    }
    poll()
    return () => {
      cancelled = true
      if (timer) window.clearTimeout(timer)
    }
  }, [taskId])

  // 长任务终态回写：轮询与「停止」两条路径都汇聚到 task，统一在此落地。
  // 用 getState() 非订阅调用，避免订阅每个流式 chunk 都会变的 messages；
  // data.taskTerminal 幂等判断防止写入触发重渲染后再写一次。
  useEffect(() => {
    const st = task?.status
    if (!cardId || !st) return
    if (st !== 'completed' && st !== 'failed' && st !== 'cancelled') return
    if (data.taskTerminal === st) return
    useChatStore.getState().setTaskTerminal(cardId, st)
  }, [cardId, task?.status, data.taskTerminal])

  const stopTask = async () => {
    if (!taskId) return
    try {
      const res = await fetch(authedUrl(`/api/task-jobs/${encodeURIComponent(taskId)}/cancel`), {
        method: 'POST',
      })
      if (res.ok) {
        const payload = await res.json()
        setTask(payload.task as LongTaskState)
      }
    } catch {
      /* 取消失败时保持当前状态，由轮询兜底 */
    }
  }

  const status = task?.status || 'queued'
  const progress = Math.max(0, Math.min(100, Number(task?.progress || 0)))
  const active = status === 'queued' || status === 'running'
  const failed = status === 'failed' || status === 'cancelled'
  const badgeVariant = failed ? 'danger' : status === 'completed' ? 'success' : 'default'

  return (
    <Card className={failed ? 'border-maia-danger' : 'border-maia-border'}>
      <CardHeader>
        <div className="flex items-center gap-2">
          {active
            ? <Activity className="h-4 w-4 text-blue-500 animate-pulse" />
            : failed
              ? <XCircle className="h-4 w-4 text-maia-danger" />
              : <CheckCircle2 className="h-4 w-4 text-emerald-500" />}
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant={badgeVariant}>{TASK_STATUS_LABEL[status]}</Badge>
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary">{task?.message || summary}</p>
        <div className="mt-2 h-1.5 bg-maia-border rounded-full overflow-hidden">
          <div
            className={failed
              ? 'h-full bg-maia-danger rounded-full'
              : 'h-full bg-maia-accent rounded-full transition-all'}
            style={{ width: `${progress}%` }}
          />
        </div>
        <div className="mt-2 flex items-center justify-between text-[12px] text-maia-text-secondary">
          <span>{progress}%{task?.phase ? ` · ${task.phase}` : ''}</span>
          {active ? (
            <Button variant="ghost" size="sm" onClick={stopTask}>
              <Timer className="h-3.5 w-3.5 mr-1" />停止
            </Button>
          ) : null}
        </div>
        {Array.isArray(task?.progress_detail) && task.progress_detail.length > 0 ? (
          <div className="mt-2 rounded border border-maia-border bg-maia-surface px-2 py-1.5">
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] font-mono text-maia-text-secondary">
              {task.progress_detail.map((row, i) => (
                <span key={`${row.label}-${i}`}>
                  {row.label} {typeof row.value === 'number' ? (Number.isInteger(row.value) ? String(row.value) : row.value.toFixed(4)) : String(row.value)}
                </span>
              ))}
            </div>
            {task?.progress_batch ? (
              <div className="mt-1 flex items-center gap-2">
                <span className="text-[10px] text-maia-text-muted shrink-0">{task.progress_batch.label}</span>
                <div className="flex-1 h-1 bg-maia-border rounded-full overflow-hidden">
                  <div
                    className="h-full bg-maia-accent/60"
                    style={{ width: `${task.progress_batch.total ? (task.progress_batch.done / task.progress_batch.total) * 100 : 0}%` }}
                  />
                </div>
                <span className="text-[10px] font-mono text-maia-text-muted shrink-0">
                  {task.progress_batch.done}/{task.progress_batch.total}
                </span>
              </div>
            ) : null}
          </div>
        ) : null}
        {task?.log_tail ? (
          <div className="mt-2">
            <button
              className="text-[12px] text-maia-accent hover:underline"
              onClick={() => setShowLog(v => !v)}
            >{showLog ? '收起日志' : '查看实时日志'}</button>
            {showLog && (
              <pre className="mt-1 max-h-96 overflow-auto rounded bg-maia-bg border border-maia-border p-2 text-[11px] font-mono whitespace-pre-wrap break-all">
                {task.log_tail
                  .split('\n')
                  .map(line => {
                    // CRLF 行尾的 \r 要去掉；行内 \r（tqdm 覆盖）取最后一段非空内容
                    const parts = line.split('\r').filter(s => s.length > 0)
                    return parts.length ? parts[parts.length - 1] : ''
                  })
                  .filter(line => line.trim())
                  .join('\n')}
              </pre>
            )}
          </div>
        ) : null}
        {/* 任务产物：钩子按通用协议写 result_title / result_metrics / result_panels，
            平台出口把每个 panel 的 image_path 登记成 *_id。前端不认业务类型——
            新增任务只要按同样三个键回传，这里就能渲染。 */}
        {status === 'completed' ? (() => {
          const md = (task?.metadata || {}) as Record<string, unknown>
          const metrics = (md.result_metrics || {}) as Record<string, unknown>
          const raw = Array.isArray(md.result_panels) ? md.result_panels : []
          const panels = raw
            .map(p => (p && typeof p === 'object' ? p as Record<string, unknown> : null))
            .map(p => (p
              ? {
                  label: String(p.label || ''),
                  fid: String(p.image_path_id || p.imageId || ''),
                }
              : null))
            .filter((p): p is { label: string; fid: string } => !!p && !!p.fid)
          const metricEntries = Object.entries(metrics)
          if (!panels.length && !metricEntries.length) return null
          return (
            <div className="mt-3 border-t border-maia-border pt-2">
              <p className="text-[12px] font-medium text-maia-text mb-1">
                {String(md.result_title || '任务产物')}
              </p>
              {metricEntries.length ? (
                <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] font-mono text-maia-text-secondary">
                  {metricEntries.map(([k, v]) => (
                    <span key={k}>{k}: {typeof v === 'number' ? (Number.isInteger(v) ? String(v) : v.toFixed(4)) : String(v)}</span>
                  ))}
                </div>
              ) : null}
              <div className="mt-2 grid grid-cols-1 gap-2">
                {panels.map((p, i) => (
                  <div key={`${p.label}-${i}`}>
                    <p className="text-[11px] text-maia-text-muted mb-0.5">{p.label}</p>
                    <img
                      src={authedUrl(fileUrl(p.fid))}
                      alt={p.label}
                      className="w-full max-h-[260px] object-contain rounded border border-maia-border bg-maia-bg"
                    />
                  </div>
                ))}
              </div>
            </div>
          )
        })() : null}
        {pollError ? <p className="mt-1 text-[12px] text-maia-danger">{pollError}</p> : null}
      </CardBody>
    </Card>
  )
}

// ---- Result Summary Card ----

function ResultSummaryCard({ title, summary, data }: { title: string; summary: string; data: Record<string, unknown> }) {
  const result = (data.result as Record<string, unknown>) || {}
  // 失败判定：data 显式带 error，或工具返回了**明确的非 success** status。
  // status 缺失（旧卡片、空 result {}）视为中性/成功——不能把无法判定的
  // 历史数据一律标红（旧数据里工具失败只走独立 error 事件、不落此卡）。
  const hasError = data.error !== undefined && data.error !== null && data.error !== ''
  const resultStatus = typeof result.status === 'string' ? result.status : ''
  const failed = hasError || (!!resultStatus && resultStatus !== 'success')
  const toolId = typeof data.tool_id === 'string' ? data.tool_id : ''

  return (
    <Card className={failed ? 'border-maia-danger bg-maia-danger-bg' : 'border-maia-card-green bg-maia-card-green'}>
      <CardHeader>
        <div className="flex items-center gap-2">
          {failed
            ? <XCircle className="h-4 w-4 text-maia-danger" />
            : <CheckCircle2 className="h-4 w-4 text-emerald-500" />}
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant={failed ? 'danger' : 'success'}>{failed ? '失败' : '完成'}</Badge>
        </div>
      </CardHeader>
      <CardBody>
        <p className={`text-[13px] mb-2 ${failed ? 'text-maia-danger' : 'text-maia-text-secondary'}`}>{summary}</p>
        {!failed || Object.keys(result).length > 0 ? <ResultBody result={result} toolId={toolId} /> : null}
      </CardBody>
    </Card>
  )
}

// ---- Result Body（结果数据/图片/表格/文件渲染，供结果卡与执行卡回灌共用） ----

function ResultBody({ result, toolId }: { result: Record<string, unknown>; toolId?: string }) {
  const outputFormat = (result.output_format as string) || ''
  const outputData = (result.data as Record<string, unknown>) || {}
  return (
    <>
      <FullResult result={result} />
      <RobotGateDetails result={result} toolId={toolId} />
      {outputFormat === 'image' && <ImageOutput data={outputData} />}
      {((outputData.columns as unknown[])?.length > 0 || (outputData.rows as unknown[])?.length > 0) && (
        <TableOutput data={outputData} />
      )}
      {outputFormat === 'table' && !(outputData.columns as unknown[])?.length && (
        <TableOutput data={outputData} />
      )}
      {outputFormat === 'file' && <FileOutput data={outputData} />}
    </>
  )
}

// ---- 机器人工具（robot-observe / ptz-closed-loop-control）：安全门与执行详情折叠 ----

const ROBOT_TOOL_IDS = new Set(['robot-observe', 'ptz-closed-loop-control'])

interface RobotStepView {
  seq?: number
  tool_id?: string
  params?: Record<string, unknown> | null
  channel?: number | null
  ability?: string
  phase?: string
  code?: string | null
  evidence?: string | null
  skipped?: boolean
  skip_reason?: string
  elapsed_ms?: number
  policy?: Record<string, unknown> | null
  result?: Record<string, unknown> | null
}

const PHASE_LABELS: Record<string, string> = {
  SUCCEEDED: '成功',
  FAILED: '失败',
  REJECTED: '被拒绝',
  TIMEOUT: '未确认（超时）',
  DUPLICATE: '重复',
  ACCEPTED: '已受理',
  RUNNING: '执行中',
}

const EVIDENCE_LABELS: Record<string, string> = {
  gateway: '网关受理',
  sdk: '设备 SDK 确认',
  telemetry: '遥测到位',
  server: '服务端结果',
}

const EVIDENCE_HINTS: Record<string, string> = {
  gateway: '网关已受理/返回；只读查询是网关返回的有效结果，控制动作仅表示网关收到，不代表设备到位',
  sdk: '设备 SDK 已确认收到指令，不代表已执行到位',
  telemetry: '已读真实状态遥测并确认到位/稳定',
  server: '服务端确认（如媒体文件就绪）',
}

function phaseLabel(phase: unknown): string {
  const key = String(phase || '')
  return PHASE_LABELS[key] || key
}

function evidenceLabel(ev: unknown): string {
  const key = String(ev || '')
  return EVIDENCE_LABELS[key] || key
}

function visibleWarnings(resultObj: Record<string, unknown> | null): string[] {
  const raw = resultObj && Array.isArray(resultObj.warnings)
    ? (resultObj.warnings as unknown[]) : []
  return raw.map(String).filter((w) => w && w !== 'mission_placeholder')
}

function fmtNum(v: unknown): string {
  if (typeof v !== 'number') return '-'
  return Number.isInteger(v) ? String(v) : v.toFixed(1)
}

function xyzText(v: unknown): string | null {
  if (!v || typeof v !== 'object') return null
  const o = v as Record<string, unknown>
  const parts = ['p', 't', 'z']
    .filter((k) => typeof o[k] === 'number')
    .map((k) => `${k}=${fmtNum(o[k])}`)
  return parts.length ? parts.join(' ') : null
}

function summarizeStepData(toolId: string, data: Record<string, unknown> | null): string | null {
  if (!data) return null
  switch (toolId) {
    case 'ptz_position_set': {
      const target = xyzText(data.target)
      const reported = xyzText(data.reported)
      if (!target && !reported) return null
      return `目标 ${target || '-'} · 实际 ${reported || '-'} · ${data.settled === true ? '已到位' : '未确认到位'}`
    }
    case 'ptz_center': {
      const reported = xyzText(data.reported)
      return `${data.settled === true ? '已稳定' : '未确认稳定'}${reported ? ` · 实际 ${reported}` : ''}`
    }
    case 'ptz_move': {
      const stop = data.stop && typeof data.stop === 'object'
        ? (data.stop as Record<string, unknown>) : null
      const stopTxt = stop
        ? (stop.accepted === true ? '补停已受理' : `补停未确认${stop.code ? `（${String(stop.code)}）` : ''}`)
        : null
      return [data.accepted === true ? '已受理' : '未受理', stopTxt].filter(Boolean).join(' · ')
    }
    case 'ptz_zoom': {
      const dir = data.direction === 'in' ? '拉近'
        : data.direction === 'out' ? '拉远'
          : data.direction === 'stop' ? '停止变焦' : null
      const stop = data.stop && typeof data.stop === 'object'
        ? (data.stop as Record<string, unknown>) : null
      const stopTxt = stop ? (stop.accepted === true ? '补停已受理' : '补停未确认') : null
      return [dir, data.accepted === true ? '已受理' : '未受理', stopTxt].filter(Boolean).join(' · ') || null
    }
    case 'ptz_stop':
      return data.accepted === true ? '停止已受理' : '停止未受理'
    case 'photo_capture': {
      const parts: string[] = []
      if (typeof data.file_id === 'string' && data.file_id) parts.push(`文件 ${data.file_id}`)
      if (data.download_state === 'RECEIPT_ONLY') parts.push('仅回执模式（未落盘）')
      else if (typeof data.sha256 === 'string' && data.sha256) parts.push(`校验 ${data.sha256.slice(0, 12)}…`)
      if (typeof data.local_path === 'string' && data.local_path) parts.push(`路径 ${data.local_path}`)
      return parts.join(' · ') || null
    }
    case 'thermal_measure_once': {
      const hasTemp = typeof data.average === 'number' || typeof data.min === 'number' || typeof data.max === 'number'
      if (!hasTemp) return null
      return `平均 ${fmtNum(data.average)} / 最低 ${fmtNum(data.min)} / 最高 ${fmtNum(data.max)} · 采样 ${String(data.sample_count ?? '-')}`
    }
    default:
      return null
  }
}

function parseRobotPayload(result: Record<string, unknown>): Record<string, unknown> | null {
  const data = result.data
  if (!data || typeof data !== 'object') return null
  const text = (data as Record<string, unknown>).text
  if (typeof text !== 'string' || !text) return null
  try {
    const parsed: unknown = JSON.parse(text)
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>) : null
  } catch {
    return null
  }
}

function policyOf(resultObj: unknown): Record<string, unknown> | null {
  if (!resultObj || typeof resultObj !== 'object') return null
  const data = (resultObj as Record<string, unknown>).data
  if (!data || typeof data !== 'object') return null
  const pol = (data as Record<string, unknown>).policy
  return pol && typeof pol === 'object' ? (pol as Record<string, unknown>) : null
}

function checkNameLabel(name: string): string {
  switch (name) {
    case 'risk': return '风险级别'
    case 'mission': return 'Mission 授权'
    case 'capability': return '能力注册'
    case 'estop': return '急停状态'
    default: return name
  }
}

function checkStatusLabel(status: string): string {
  switch (status) {
    case 'pass': return '通过'
    case 'deny': return '未通过'
    case 'not_applicable': return '不适用'
    case 'unknown': return '未知'
    default: return status
  }
}

const RISK_LABELS: Record<string, string> = {
  R0: '只读',
  R1: '控制',
  SAFE: '停止类',
}

function riskLabel(risk: unknown): string {
  const key = String(risk || '')
  return RISK_LABELS[key] ? `${RISK_LABELS[key]}（${key}）` : key
}

function formatDuration(ms: unknown): string {
  if (typeof ms !== 'number' || ms < 0) return ''
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function PolicyLines({ policy }: { policy: Record<string, unknown> }) {
  const allowed = policy.allowed === true
  const denied = (policy.denied && typeof policy.denied === 'object')
    ? (policy.denied as Record<string, unknown>) : null
  const checks = Array.isArray(policy.checks)
    ? (policy.checks as Array<Record<string, unknown>>) : []
  const risk = policy.risk ? ` · ${riskLabel(policy.risk)}` : ''
  const compactChecks = checks
    .map((c) => `${checkNameLabel(String(c.name || ''))}${checkStatusLabel(String(c.status || ''))}`)
    .join(' · ')
  return (
    <div className="space-y-1">
      <div className={allowed ? 'text-emerald-600' : 'text-maia-danger'}>
        安全门：{allowed
          ? `放行${risk}`
          : `拒绝${risk}（${checkNameLabel(String(denied?.check || '未知项'))}）${denied?.reason ? ` — ${String(denied.reason)}` : ''}`}
      </div>
      {checks.length > 0 && (allowed
        ? <div className="text-[11px] text-maia-text-muted">检查：{compactChecks}</div>
        : (
          <ul className="pl-3 space-y-0.5 text-[11px] text-maia-text-muted">
            {checks.map((c, i) => (
              <li key={i}>
                {checkNameLabel(String(c.name || ''))}：{checkStatusLabel(String(c.status || ''))}
                {c.detail ? ` — ${String(c.detail)}` : ''}
              </li>
            ))}
          </ul>
        ))}
    </div>
  )
}

function RobotGateDetails({ result, toolId }: { result: Record<string, unknown>; toolId?: string }) {
  const payload = parseRobotPayload(result)
  if (!toolId || !ROBOT_TOOL_IDS.has(toolId) || !payload) return null
  const steps = Array.isArray(payload.steps) ? (payload.steps as RobotStepView[]) : null
  const payloadPolicy = policyOf(payload)
  const deniedSteps = steps
    ? steps.filter((s) => policyOf(s?.result)?.allowed === false).length
    : (payloadPolicy?.allowed === false ? 1 : 0)
  const toolLabel = toolId === 'ptz-closed-loop-control' ? '云台控制' : '只读观测'

  return (
    <details className="mt-1">
      <summary className="text-[12px] text-maia-text-muted cursor-pointer hover:text-maia-text">
        安全门与执行详情（{toolLabel}）
      </summary>
      <div className="mt-1 p-2 rounded bg-maia-surface border border-maia-border text-[12px] text-maia-text-secondary space-y-2">
        <div className="text-[11px] text-maia-text-muted leading-[17px]">
          证据等级：网关受理＝网关已收到/返回（控制动作不代表到位）；遥测到位＝已读设备实时状态确认；设备 SDK 确认＝设备收到指令；服务端结果＝服务端确认（如文件就绪）。
        </div>
        {steps ? (
          <>
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-maia-text">
              <span className={deniedSteps > 0 ? 'text-maia-danger' : ''}>
                安全门：{deniedSteps > 0 ? `${deniedSteps} 步被拒绝` : '全部放行'}
              </span>
              {typeof payload.mode === 'string' && (
                <span>模式：{payload.mode === 'test' ? '全量测试' : payload.mode === 'operate' ? '单步操作' : payload.mode}</span>
              )}
              {typeof payload.passed === 'number' && (
                <span>通过 {String(payload.passed)} / 尝试 {String(payload.total ?? steps.length)}</span>
              )}
              {typeof payload.planned_total === 'number' && <span>计划 {String(payload.planned_total)} 步</span>}
              {typeof payload.broken === 'number' && payload.broken > 0 && (
                <span className="text-maia-danger">断链 {String(payload.broken)} 步</span>
              )}
            </div>
            {Array.isArray(payload.reasons) && (payload.reasons as unknown[]).length > 0 && (
              <div>
                <div className="text-maia-text-muted mb-0.5">汇总说明</div>
                <ul className="pl-3 space-y-0.5">
                  {(payload.reasons as unknown[]).map((r, i) => <li key={i}>{String(r)}</li>)}
                </ul>
              </div>
            )}
            <div className="space-y-1.5">
              {steps.map((s, idx) => {
                const stepResult = s?.result && typeof s.result === 'object'
                  ? (s.result as Record<string, unknown>) : null
                const stepPolicy = policyOf(stepResult)
                const denied = stepPolicy?.allowed === false
                const allowedPolicy = !denied && s?.policy && typeof s.policy === 'object'
                  ? (s.policy as Record<string, unknown>) : null
                const phaseRaw = s?.phase ?? stepResult?.phase
                const phase = phaseLabel(phaseRaw)
                const success = String(phaseRaw || '') === 'SUCCEEDED' && !denied
                const code = s?.code ?? stepResult?.code
                const evidence = s?.evidence ?? stepResult?.evidence
                const rawMsg = typeof stepResult?.message === 'string' ? stepResult.message : ''
                const msg = rawMsg && rawMsg !== '完成' && !rawMsg.startsWith('完成（证据=') ? rawMsg : ''
                const warns = visibleWarnings(stepResult)
                const reqId = typeof stepResult?.request_id === 'string' ? stepResult.request_id : ''
                const dataObj = stepResult && stepResult.data && typeof stepResult.data === 'object'
                  ? (stepResult.data as Record<string, unknown>) : null
                const stepSummary = !s?.skipped
                  ? summarizeStepData(String(s?.tool_id || ''), dataObj) : null
                const params = s?.params && typeof s.params === 'object'
                  ? (s.params as Record<string, unknown>) : null
                const paramText = params && !s?.skipped
                  ? Object.entries(params)
                    .map(([k, v]) => `${k}=${typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)}`)
                    .join(' · ')
                  : ''
                const elapsed = formatDuration(s?.elapsed_ms)
                const verify = dataObj && dataObj.verify && typeof dataObj.verify === 'object'
                  ? (dataObj.verify as Record<string, unknown>) : null
                const polls = verify && typeof verify.polls === 'number' ? verify.polls : null
                const verifyElapsed = verify && typeof verify.elapsed_ms === 'number'
                  ? formatDuration(verify.elapsed_ms) : ''
                const samples = verify && Array.isArray(verify.samples)
                  ? (verify.samples as unknown[]) : []
                return (
                  <div key={idx} className="border-t border-maia-border-light pt-1.5 space-y-1">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                      <span className="text-maia-text-muted">#{String(s?.seq ?? idx + 1)}</span>
                      <span className="font-medium text-maia-text">{String(s?.ability || s?.tool_id || '')}</span>
                      {s?.channel !== null && s?.channel !== undefined && (
                        <span className="text-maia-text-muted">通道 {String(s.channel)}</span>
                      )}
                      {s?.skipped ? (
                        <span className="text-maia-text-muted">已跳过{s?.skip_reason ? `（${String(s.skip_reason)}）` : ''}</span>
                      ) : (
                        <>
                          <span className={success ? 'text-emerald-600' : 'text-maia-danger'}>{phase || '—'}</span>
                          {code && code !== 'OK' && (
                            <span className="text-maia-danger">结果码 {String(code)}</span>
                          )}
                          {evidence ? (
                            <span className="text-maia-text-muted">
                              证据：{evidenceLabel(evidence)}
                            </span>
                          ) : null}
                          {elapsed ? <span className="text-maia-text-muted">耗时 {elapsed}</span> : null}
                        </>
                      )}
                    </div>
                    {paramText ? <div className="text-[11px] text-maia-text-muted">参数：{paramText}</div> : null}
                    {stepSummary ? <div className="text-[11px] text-maia-text">{stepSummary}</div> : null}
                    {msg ? <div className="text-[11px] text-maia-text-muted">{msg}</div> : null}
                    {polls !== null ? (
                      <div className="text-[11px] text-maia-text-muted">
                        遥测轮询 {polls} 次{verifyElapsed ? `，耗时 ${verifyElapsed}` : ''}
                        {samples.length > 0 ? (
                          <details className="mt-0.5">
                            <summary className="cursor-pointer hover:text-maia-text">采样过程</summary>
                            <pre className="mt-1 p-1.5 rounded bg-maia-bg border border-maia-border-light max-h-[160px] overflow-auto whitespace-pre-wrap">
                              {JSON.stringify(samples, null, 2)}
                            </pre>
                          </details>
                        ) : null}
                      </div>
                    ) : null}
                    {warns.length > 0 ? (
                      <div className="text-[11px] text-amber-600">警告：{warns.join('、')}</div>
                    ) : null}
                    {denied && stepPolicy ? <PolicyLines policy={stepPolicy} /> : null}
                    {allowedPolicy ? <PolicyLines policy={allowedPolicy} /> : null}
                    <div className="flex flex-wrap items-center gap-x-3 text-[11px] text-maia-text-muted">
                      {reqId ? <span className="font-mono select-all">请求 {reqId}</span> : null}
                      {stepResult && dataObj ? (
                        <details>
                          <summary className="cursor-pointer hover:text-maia-text">结果数据</summary>
                          <pre className="mt-1 p-1.5 rounded bg-maia-bg border border-maia-border-light max-h-[160px] overflow-auto whitespace-pre-wrap">
                            {JSON.stringify(dataObj, null, 2)}
                          </pre>
                        </details>
                      ) : null}
                    </div>
                  </div>
                )
              })}
            </div>
          </>
        ) : (
          <>
            {payloadPolicy ? <PolicyLines policy={payloadPolicy} /> : <div>安全门：放行（只读动作，只做风险级别判定）</div>}
            <div className="flex flex-wrap gap-x-3 gap-y-1">
              {typeof payload.phase === 'string' && <span>阶段：{phaseLabel(payload.phase)}</span>}
              {typeof payload.code === 'string' && payload.code !== 'OK' && (
                <span className="text-maia-danger">结果码：{payload.code}</span>
              )}
              {typeof payload.evidence === 'string' && (
                <span className="text-maia-text-muted" title={EVIDENCE_HINTS[payload.evidence] || ''}>
                  证据：{evidenceLabel(payload.evidence)}
                </span>
              )}
              {typeof payload.request_id === 'string' && (
                <span className="font-mono text-[11px] select-all">请求 {payload.request_id}</span>
              )}
            </div>
            {typeof payload.message === 'string' && payload.message && <div>{payload.message}</div>}
            {visibleWarnings(payload).length > 0 && (
              <div className="text-amber-600">警告：{visibleWarnings(payload).join('、')}</div>
            )}
            {payload.data && typeof payload.data === 'object' ? (
              <details className="text-[11px]">
                <summary className="cursor-pointer text-maia-text-muted">返回数据</summary>
                <pre className="mt-1 p-1.5 rounded bg-maia-bg border border-maia-border-light max-h-[160px] overflow-auto whitespace-pre-wrap">
                  {JSON.stringify(payload.data, null, 2)}
                </pre>
              </details>
            ) : null}
          </>
        )}
        <RobotRecordLookup />
      </div>
    </details>
  )
}

function RobotRecordLookup() {
  const [rid, setRid] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [data, setData] = useState<Record<string, unknown> | null>(null)

  const load = async (requestId?: string) => {
    setBusy(true)
    setErr('')
    try {
      const url = requestId
        ? `/api/robot/records/${encodeURIComponent(requestId)}`
        : '/api/robot/records?limit=10'
      const res = await fetch(url)
      const body: unknown = await res.json().catch(() => ({}))
      const obj = (body && typeof body === 'object') ? (body as Record<string, unknown>) : {}
      if (!res.ok) throw new Error(String(obj.detail || `HTTP ${res.status}`))
      setData(obj)
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
      setData(null)
    } finally {
      setBusy(false)
    }
  }

  const records = data && Array.isArray(data.records)
    ? (data.records as Array<Record<string, unknown>>) : []
  const detailResult = data && data.result && typeof data.result === 'object'
    ? (data.result as Record<string, unknown>) : null

  return (
    <details className="text-[11px] border-t border-maia-border-light pt-1.5">
      <summary className="cursor-pointer text-maia-text-muted hover:text-maia-text">按请求编号查历史 / 审计记录</summary>
      <div className="mt-1 space-y-1.5">
        <div className="flex items-center gap-1.5">
          <input
            value={rid}
            onChange={(e) => setRid(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') void load(rid.trim() || undefined) }}
            placeholder="请求编号（留空看最近 10 条）"
            className="h-6 flex-1 min-w-0 rounded border border-maia-border bg-maia-bg px-2 text-[11px] text-maia-text outline-none focus:border-maia-accent/40"
          />
          <button
            type="button"
            disabled={busy}
            onClick={() => void load(rid.trim() || undefined)}
            className="h-6 px-2 rounded border border-maia-border hover:border-maia-accent/50 hover:text-maia-accent disabled:opacity-50"
          >
            {busy ? '查询中…' : rid.trim() ? '按编号查' : '看最近记录'}
          </button>
        </div>
        {err ? <div className="text-maia-danger">{err}</div> : null}
        {records.length > 0 ? (
          <div className="space-y-0.5">
            {records.map((r, i) => (
              <div key={i} className="flex flex-wrap gap-x-2 text-[11px] text-maia-text-muted">
                <span className="font-mono text-maia-text select-all">{String(r.request_id || '')}</span>
                <span>{String(r.tool || '')}</span>
                <span>{phaseLabel(r.phase)}</span>
                {r.evidence ? <span>证据：{evidenceLabel(r.evidence)}</span> : null}
                {r.error_code ? <span className="text-maia-danger">{String(r.error_code)}</span> : null}
                {typeof r.elapsed_ms === 'number' ? <span>{formatDuration(r.elapsed_ms)}</span> : null}
                {typeof r.created_at === 'number'
                  ? <span>{new Date(r.created_at).toLocaleString('zh-CN', { hour12: false })}</span> : null}
              </div>
            ))}
          </div>
        ) : null}
        {detailResult ? (
          <details>
            <summary className="cursor-pointer text-maia-text-muted hover:text-maia-text">完整结果</summary>
            <pre className="mt-1 p-1.5 rounded bg-maia-bg border border-maia-border-light max-h-[220px] overflow-auto whitespace-pre-wrap">
              {JSON.stringify(detailResult, null, 2)}
            </pre>
          </details>
        ) : null}
      </div>
    </details>
  )
}

// ── Full Result Display ──

function prettyFullResult(result: Record<string, unknown>): string {
  const data = result.data
  if (data && typeof data === 'object') {
    const text = (data as Record<string, unknown>).text
    if (typeof text === 'string' && text) {
      try {
        const parsed: unknown = JSON.parse(text)
        return JSON.stringify({ ...result, data: { ...(data as Record<string, unknown>), text: parsed } }, null, 2)
      } catch {
        // 非 JSON 文本（普通字符串输出）保持原样
      }
    }
  }
  return JSON.stringify(result, null, 2)
}

function FullResult({ result }: { result: Record<string, unknown> }) {
  const pretty = prettyFullResult(result)
  return (
    <details className="mt-2">
      <summary className="text-[12px] text-maia-text-muted cursor-pointer hover:text-maia-text">完整返回数据</summary>
      <pre className="mt-1 p-2 rounded bg-maia-surface border border-maia-border text-[12px] font-mono leading-[18px] max-h-[320px] overflow-auto whitespace-pre-wrap break-words">
        {pretty}
      </pre>
    </details>
  )
}

// ── Visual Output Components ──

/** 从卡片 data 中取后端注入的 file_id（后端 register_result_paths 注入
 *  `<key>_id` 与驼峰 `<camel>Id` 两种别名），全都没有则返回 null。 */
function pickFileId(data: Record<string, unknown>, pathKeys: string[]): string | null {
  for (const key of pathKeys) {
    const snake = data[`${key}_id`]
    if (typeof snake === 'string' && snake) return snake
    const head = key.replace(/_path$/, '')
    const camel = head.split('_')[0] + head.split('_').slice(1).map(w => w[0].toUpperCase() + w.slice(1)).join('') + 'Id'
    const camelVal = data[camel]
    if (typeof camelVal === 'string' && camelVal) return camelVal
  }
  return null
}

const PATH_KEYS = ['image_path', 'file_path', 'output_path', 'audio_path', 'plot_path']

function ImageOutput({ data }: { data: Record<string, unknown> }) {
  const imagePath = (data.image_path || data.path) as string | undefined
  const fileId = pickFileId(data, PATH_KEYS)
  const [error, setError] = useState(false)
  if (!fileId) return <p className="text-[13px] text-maia-text-muted">图片已不可用（旧卡片，无文件凭证）</p>

  // <img> 原生请求带不了 Authorization 头：多用户模式追加 ?auth_token=
  const src = authedUrl(fileUrl(fileId))

  return (
    <div className="mt-2 rounded-lg overflow-hidden border border-maia-border">
      {error ? (
        <div className="p-3 text-[13px] text-maia-danger bg-maia-danger-bg">
          图片加载失败: {imagePath || fileId}
        </div>
      ) : (
        <img
          src={src}
          alt="工具输出图片"
          className="w-full max-h-[400px] object-contain bg-maia-bg"
          onError={() => setError(true)}
        />
      )}
    </div>
  )
}

function TableOutput({ data }: { data: Record<string, unknown> }) {
  const columns = (data.columns as string[]) || []
  const rows = (data.rows as unknown[][]) || []

  if (columns.length === 0) return <p className="text-[13px] text-maia-text-muted">表格数据不可用</p>

  return (
    <div className="mt-2 rounded-lg border border-maia-border overflow-auto max-h-[300px]">
      <table className="w-full text-[13px]">
        <thead className="bg-maia-bg">
          <tr>
            {columns.map((col, i) => (
              <th key={i} className="px-3 py-2 text-left font-medium text-maia-text-secondary border-b border-maia-border whitespace-nowrap">
                {col}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i} className="hover:bg-maia-bg">
              {(row as unknown[]).map((cell, j) => (
                <td key={j} className="px-3 py-1.5 text-maia-text border-b border-maia-border-light whitespace-nowrap">
                  {String(cell ?? '')}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

// ── File Output (audio player / download link) ──

const AUDIO_EXTENSIONS = ['.wav', '.mp3', '.ogg', '.flac', '.aac', '.m4a', '.wma', '.webm', '.aiff', '.aifc', '.aif']

function FileOutput({ data }: { data: Record<string, unknown> }) {
  const filePath = (data.file_path || data.path || data.output_path) as string | undefined
  const fileId = pickFileId(data, PATH_KEYS)
  const [audioUrl, setAudioUrl] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  // 文件名仍从路径字段取 basename（仅展示用，无访问能力）
  const fileName = filePath ? (filePath.split('/').pop() || filePath) : ''
  const ext = fileName.slice(fileName.lastIndexOf('.')).toLowerCase()
  const isAudio = AUDIO_EXTENSIONS.includes(ext)

  // 供 <a href> 直链/点击下载使用：追加 auth_token（fetch 走头注入，参数无害）
  const downloadUrl = fileId ? authedUrl(fileUrl(fileId)) : ''

  // 音频文件通过 fetch → Blob → ObjectURL 加载，避免跨域和 Range 请求问题
  useEffect(() => {
    if (!isAudio || !downloadUrl) return
    let cancelled = false
    setLoading(true)
    fetch(downloadUrl)
      .then(res => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`)
        return res.blob()
      })
      .then(blob => {
        if (!cancelled) {
          setAudioUrl(URL.createObjectURL(blob))
          setLoading(false)
        }
      })
      .catch(() => {
        if (!cancelled) setLoading(false)
      })
    return () => { cancelled = true }
  }, [downloadUrl, isAudio])

  if (!fileId) return <p className="text-[13px] text-maia-text-muted">文件已不可用（旧卡片，无文件凭证）</p>

  return (
    <div className="mt-2 rounded-lg border border-maia-border overflow-hidden">
      {isAudio ? (
        <div className="p-3 bg-maia-bg">
          <div className="flex items-center gap-2 mb-2">
            <Volume2 className="h-4 w-4 text-emerald-500" />
            <span className="text-[13px] font-medium text-maia-text">{fileName}</span>
          </div>
          {loading ? (
            <div className="flex items-center gap-2 text-[13px] text-maia-text-muted py-2">
              <div className="h-3 w-3 rounded-full border-2 border-maia-border border-t-maia-accent animate-spin" />
              加载音频...
            </div>
          ) : audioUrl ? (
            <audio controls className="w-full" preload="auto" src={audioUrl}>
              <p className="text-[13px] text-maia-text-muted">
                您的浏览器不支持直接播放此音频格式，
                <a href={downloadUrl} target="_blank" className="text-maia-accent underline ml-1">点击下载</a>
              </p>
            </audio>
          ) : (
            <div className="text-[13px] text-maia-text-muted">
              音频加载失败，
              <a href={downloadUrl} target="_blank" className="text-maia-accent underline ml-1">点击下载文件</a>
            </div>
          )}
        </div>
      ) : (
        <a
          href={downloadUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="flex items-center gap-2 p-3 text-[13px] text-maia-accent hover:bg-maia-bg transition-colors"
        >
          <Download className="h-4 w-4" />
          <span className="truncate flex-1">{fileName}</span>
          <span className="text-maia-text-muted shrink-0">下载</span>
        </a>
      )}
    </div>
  )
}

// ── Create Tool Card ──

function CreateToolCard({ title, summary, data }: { title: string; summary: string; data: Record<string, unknown> }) {
  const setActiveView = useUIStore((s) => s.setActiveView)
  const desc = (data.description as string) || summary

  const handleCreate = () => {
    if (!useAuthStore.getState().requireLogin()) return
    useToolEditorStore.getState().prefill(desc)
    setActiveView('tool-editor')
  }

  return (
    <Card className="border-maia-card-purple bg-maia-card-purple">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Wrench className="h-4 w-4 text-maia-accent" />
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant="accent">新工具</Badge>
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-3">{summary}</p>
        <Button size="sm" className="text-[13px]" onClick={handleCreate}>
          创建新工具 <ArrowRight className="h-3 w-3" />
        </Button>
      </CardBody>
    </Card>
  )
}

// ── Add Workspace Tool Card（工具仓库有货但不在工具空间） ──

function AddWorkspaceToolCard({ title, summary, data }: { title: string; summary: string; data: Record<string, unknown> }) {
  const sendDirectMessage = useChatStore((s) => s.sendDirectMessage)
  const addTool = useWorkspaceToolStore((s) => s.addTool)
  const request = String(data.request || '')
  const candidates = (data.candidates as Array<{ id: string; name: string; tags?: string[]; index: number }>) || []
  // 记录已加入的工具 id，按钮变灰避免重复点击
  const [added, setAdded] = useState<string[]>([])

  const handleAdd = (t: { id: string; name: string; tags?: string[] }) => {
    addTool({ id: t.id, name: t.name, tags: t.tags || [], loadedAt: new Date().toISOString() })
    setAdded((prev) => [...prev, t.id])
    // 加入后直接重发原始需求，让助手用新工具继续处理
    if (request) sendDirectMessage(request)
  }

  return (
    <Card className="border-maia-card-blue bg-maia-card-blue">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Wrench className="h-4 w-4 text-blue-500" />
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant="default">{candidates.length} 个候选</Badge>
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        <div className="space-y-1.5">
          {candidates.map((t) => {
            const done = added.includes(t.id)
            return (
              <button
                key={t.id}
                onClick={() => !done && handleAdd(t)}
                disabled={done}
                className="w-full flex items-center gap-2 px-3 py-2 rounded border border-maia-border bg-maia-surface hover:bg-maia-accent/10 hover:border-maia-accent/40 transition-colors text-left group disabled:opacity-60 disabled:cursor-default"
              >
                <span className="flex-1 truncate text-[13px] text-maia-text">{t.name}</span>
                {done
                  ? <span className="flex items-center gap-1 text-[12px] text-emerald-600 shrink-0"><CheckCircle2 className="h-3.5 w-3.5" />已加入</span>
                  : <span className="flex items-center gap-1 text-[12px] text-maia-accent shrink-0">加入工具空间 <ArrowRight className="h-3 w-3" /></span>}
              </button>
            )
          })}
        </div>
      </CardBody>
    </Card>
  )
}

// ── Tool Confirm Card ──

function ToolConfirmCard({ cardId, title, summary, data, messageId }: {
  cardId: string; title: string; summary: string
  data: Record<string, unknown>; messageId?: string
}) {
  const sendDirectMessage = useChatStore((s) => s.sendDirectMessage)
  const markCardSelected = useChatStore((s) => s.markCardSelected)
  const resolveWorkspaceExecOp = useChatStore((s) => s.resolveWorkspaceExecOp)
  const candidates = (data.candidates as Array<{ id: string; name: string; index: number }>) || []
  const isWorkspaceExec = data.kind === 'workspace-exec'
  // 点选即消费：selected 标记落进卡片 data，按钮永久失效——历史会话里重新
  // 打开也禁止再点（重复点击会以旧参数/旧选择重新触发执行，属越权执行）。
  // 快照未带 selected 的旧历史卡按同样规则处理：只要该消息后面还有
  // 任何消息，说明这个选择早已被回答过，同样禁用。
  const answered = typeof data.selected === 'string'
  // 执行终态由 store 按 target_card_id 回写（markExecCardStatus）。只更新徽标：
  // 确认卡在时间线上位于用户选择之前，把结果搬上来会让结果卡跑到选择前面、
  // 选择卡也被改写至不可见，结果一律留在其后轮次的结果卡原位展示。
  const execStatus = String(data.exec_status || '')

  const handleSelect = (candidate: { id: string; name: string; index: number }) => {
    const label = `我选择第${candidate.index}个工具：${candidate.name}`
    if (messageId) markCardSelected(messageId, cardId, candidate.name)
    // 发送选择消息，让后端识别并继续引导参数；忙窗入队若随后被取消，凭来源定位回滚本地 selected
    sendDirectMessage(label, { messageId, cardId })
  }

  // 历史快照兜底禁用所需的"后面还有消息"判定（新数据一律走 selected 标记）
  const hasLaterMessage = useChatStore((s) => {
    if (answered || !messageId) return false
    const idx = s.messages.findIndex((m) => m.id === messageId)
    return idx >= 0 && idx < s.messages.length - 1
  })
  // 徽标与按钮禁用只看终态语义（已选/已执行/已有后续消息），不含瞬态 isSending——
  // busy ≠ expired：流尾忙窗内未作答的新卡仍显示候选数，忙窗内点击由 sendDirectMessage 排队补发。
  const disabled = answered || !!execStatus || hasLaterMessage

  return (
    <Card className="border-maia-card-amber bg-maia-card-amber">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Wrench className="h-4 w-4 text-amber-500" />
          <span className="text-[13px] font-medium">{title}</span>
          {execStatus
            ? <Badge variant={execStatus === 'failed' ? 'danger' : 'success'}>
                {execStatus === 'failed' ? '执行失败' : '已执行'}
              </Badge>
            : disabled
              ? <Badge>{answered && typeof data.selected === 'string'
                  ? (isWorkspaceExec ? String(data.selected) : `已选择 ${data.selected}`)
                  : '已失效'}</Badge>
              : <Badge variant="default">{isWorkspaceExec ? '待确认执行' : `${candidates.length} 个候选`}</Badge>}
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        {isWorkspaceExec ? (
          <div className="flex items-center gap-2">
            <button
              onClick={() => messageId && void resolveWorkspaceExecOp(messageId, cardId, 'confirm')}
              disabled={disabled}
              className={cn(
                'px-3 py-1.5 rounded border text-[13px] font-medium',
                disabled
                  ? 'border-maia-border bg-maia-bg text-maia-text-muted cursor-not-allowed opacity-60'
                  : 'border-blue-500/50 bg-blue-500/10 text-blue-600 hover:bg-blue-500/20 transition-colors',
              )}
            >
              确认执行
            </button>
            <button
              onClick={() => messageId && void resolveWorkspaceExecOp(messageId, cardId, 'cancel')}
              disabled={disabled}
              className={cn(
                'px-3 py-1.5 rounded border text-[13px]',
                disabled
                  ? 'border-maia-border bg-maia-bg text-maia-text-muted cursor-not-allowed opacity-60'
                  : 'border-maia-border bg-maia-surface text-maia-text hover:bg-maia-accent/10 transition-colors',
              )}
            >
              取消
            </button>
          </div>
        ) : (
        <div className="space-y-1.5">
          {candidates.map((c) => (
            <button
              key={c.id}
              onClick={() => handleSelect(c)}
              disabled={disabled}
              className={cn(
                'w-full flex items-center gap-2 px-3 py-2 rounded border text-left',
                disabled
                  ? 'border-maia-border bg-maia-bg text-maia-text-muted cursor-not-allowed opacity-60'
                  : 'border-maia-border bg-maia-surface hover:bg-maia-accent/10 hover:border-maia-accent/40 transition-colors group',
              )}
            >
              <span className="flex items-center justify-center h-5 w-5 rounded-full bg-maia-bg text-[12px] font-medium text-maia-text-secondary shrink-0 group-hover:bg-maia-accent group-hover:text-white">
                {c.index}
              </span>
              <span className="flex-1 truncate text-[13px] text-maia-text">{c.name}</span>
              <ArrowRight className="h-3 w-3 text-maia-text-muted shrink-0 group-hover:text-maia-accent" />
            </button>
          ))}
        </div>
        )}
      </CardBody>
    </Card>
  )
}

// ── Mode Selection Card ──

function ModeSelectionCard({ cardId, title, summary, data, messageId }: {
  cardId: string; title: string; summary: string
  data: Record<string, unknown>; messageId?: string
}) {
  const sendDirectMessage = useChatStore((s) => s.sendDirectMessage)
  const markCardSelected = useChatStore((s) => s.markCardSelected)
  const modes = (data.modes as Array<{ id: string; name: string; desc?: string; index: number }>) || []
  // 与工具选择卡一致：选过即失效，防止历史会话里重复选择以旧上下文重跑流程
  const answered = typeof data.selected === 'string'
  const hasLaterMessage = useChatStore((s) => {
    if (answered || !messageId) return false
    const idx = s.messages.findIndex((m) => m.id === messageId)
    return idx >= 0 && idx < s.messages.length - 1
  })
  const disabled = answered || hasLaterMessage

  const handleSelect = (mode: { name: string; index: number }) => {
    if (messageId) markCardSelected(messageId, cardId, mode.name)
    // 发送选择消息（回复模式名称），由后端解析并继续；忙窗入队若被取消同样支持回滚
    sendDirectMessage(mode.name, { messageId, cardId })
  }

  return (
    <Card className="border-maia-card-blue bg-maia-card-blue">
      <CardHeader>
        <div className="flex items-center gap-2">
          <Layers className="h-4 w-4 text-blue-500" />
          <span className="text-[13px] font-medium">{title}</span>
          {disabled
            ? <Badge>{answered && typeof data.selected === 'string' ? `已选择 ${data.selected}` : '已失效'}</Badge>
            : <Badge variant="default">{modes.length} 个模式</Badge>}
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        <div className="space-y-1.5">
          {modes.map((m) => (
            <button
              key={m.id || m.name}
              onClick={() => handleSelect(m)}
              disabled={disabled}
              className={cn(
                'w-full flex items-start gap-2 px-3 py-2 rounded border text-left',
                disabled
                  ? 'border-maia-border bg-maia-bg cursor-not-allowed opacity-60'
                  : 'border-maia-border bg-maia-surface hover:bg-maia-accent/10 hover:border-maia-accent/40 transition-colors group',
              )}
            >
              <span className="flex items-center justify-center h-5 w-5 rounded-full bg-maia-bg text-[12px] font-medium text-maia-text-secondary shrink-0 group-hover:bg-maia-accent group-hover:text-white">
                {m.index}
              </span>
              <span className="flex-1 min-w-0">
                <span className="block text-[13px] text-maia-text font-medium">{m.name}</span>
                {m.desc && (
                  <span className="block text-[12px] text-maia-text-muted mt-0.5 leading-snug">{m.desc}</span>
                )}
              </span>
              <ArrowRight className="h-3 w-3 text-maia-text-muted shrink-0 mt-0.5 group-hover:text-maia-accent" />
            </button>
          ))}
        </div>
      </CardBody>
    </Card>
  )
}

// ── Platform Confirm Card（对话内平台写操作的二次确认卡） ──

const CONFIRM_STATUS_LABEL: Record<string, { text: string; variant: 'success' | 'default' | 'danger' }> = {
  confirmed: { text: '已确认', variant: 'success' },
  cancelled: { text: '已取消', variant: 'default' },
  failed: { text: '未执行成功', variant: 'danger' },
  superseded: { text: '已被新操作顶替', variant: 'default' },
}

function PlatformConfirmCard({
  cardId, title, summary, data, messageId,
}: { cardId: string; title: string; summary: string; data: Record<string, unknown>; messageId?: string }) {
  const resolvePlatformOp = useChatStore((s) => s.resolvePlatformOp)
  const risk = String(data.risk || 'write')
  const isDanger = risk === 'danger'
  const status = String(data.status || 'pending')
  const submitting = data.submitting as 'confirm' | 'cancel' | undefined
  const error = data.error as string | undefined
  const tool = String(data.tool || '')
  const argsView = (data.args_view as Record<string, unknown>) || {}
  const expiresAt = Number(data.expires_at || 0)

  const [ack, setAck] = useState(false) // 高危操作须勾选后才能确认
  const [now, setNow] = useState(() => Date.now())

  const resolved = status !== 'pending'

  // 倒计时以 expires_at（秒级时间戳）为准，刷新/恢复后依然正确
  useEffect(() => {
    if (resolved || !expiresAt) return
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [resolved, expiresAt])

  const remain = expiresAt ? Math.max(0, Math.floor(expiresAt - now / 1000)) : 0
  const expired = !resolved && expiresAt > 0 && remain <= 0
  const mm = String(Math.floor(remain / 60)).padStart(2, '0')
  const ss = String(remain % 60).padStart(2, '0')

  const canConfirm = !resolved && !expired && !submitting && !!messageId && (!isDanger || ack)
  const canCancel = !resolved && !expired && !submitting && !!messageId

  const badge = resolved
    ? CONFIRM_STATUS_LABEL[status] || { text: status, variant: 'default' as const }
    : expired
      ? { text: '已过期', variant: 'default' as const }
      : isDanger
        ? { text: '高危操作', variant: 'danger' as const }
        : { text: '需确认后执行', variant: 'warning' as const }

  return (
    <Card className={isDanger ? 'border-maia-danger bg-maia-danger-bg' : 'border-maia-card-amber bg-maia-card-amber'}>
      <CardHeader>
        <div className="flex items-center gap-2">
          <ShieldAlert className={`h-4 w-4 ${isDanger ? 'text-maia-danger' : 'text-amber-500'}`} />
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant={badge.variant}>{badge.text}</Badge>
          {!resolved && !expired && expiresAt > 0 && (
            <span className="ml-auto flex items-center gap-1 text-[12px] text-maia-text-muted">
              <Timer className="h-3 w-3" />
              {mm}:{ss}
            </span>
          )}
        </div>
      </CardHeader>
      <CardBody>
        <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>
        <div className="flex items-center gap-1.5 mb-2">
          <span className="text-[12px] text-maia-text-muted">工具</span>
          <code className="text-[12px] font-mono text-maia-accent">{tool}</code>
        </div>
        {Object.keys(argsView).length > 0 && (
          <div className="rounded border border-maia-border bg-maia-surface divide-y divide-maia-border-light mb-2">
            {Object.entries(argsView).map(([k, v]) => (
              <div key={k} className="flex items-start gap-2 px-2.5 py-1.5">
                <span className="text-[12px] text-maia-text-muted shrink-0 w-24 truncate" title={k}>{k}</span>
                <span className="text-[12px] font-mono text-maia-text break-all">{typeof v === 'string' ? v : JSON.stringify(v)}</span>
              </div>
            ))}
          </div>
        )}
        {isDanger && !resolved && !expired && (
          <label className="flex items-center gap-2 mb-2 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={ack}
              onChange={(e) => setAck(e.target.checked)}
              className="accent-maia-danger"
            />
            <span className="text-[12px] text-maia-danger">我已了解此操作不可恢复，确认执行</span>
          </label>
        )}
        {error && <p className="text-[12px] text-maia-danger mb-2">{error}</p>}
        {!resolved && !expired && (
          <div className="flex gap-2">
            <Button
              size="sm"
              variant={isDanger ? 'danger' : 'default'}
              className="text-[13px]"
              disabled={!canConfirm}
              onClick={() => messageId && resolvePlatformOp(messageId, cardId, 'confirm')}
            >
              {submitting === 'confirm' ? '执行中…' : '确认执行'}
            </Button>
            <Button
              size="sm"
              variant="outline"
              className="text-[13px]"
              disabled={!canCancel}
              onClick={() => messageId && resolvePlatformOp(messageId, cardId, 'cancel')}
            >
              {submitting === 'cancel' ? '取消中…' : '取消'}
            </Button>
          </div>
        )}
      </CardBody>
    </Card>
  )
}

// ── Platform Result Card（网关回执：平台操作的唯一可信结果） ──

/** 结果卡跳转链接：按工具名映射到对应空间视图 */
const RESULT_GOTO: Record<string, { label: string; view?: ActiveView }> = {
  register_dataset: { label: '在数据空间中查看' },
  register_model: { label: '在模型空间中查看' },
  create_tool: { label: '在工具空间中查看' },
  modify_tool: { label: '在工具空间中查看' },
  create_agent: { label: '在 Agent 空间中查看' },
  create_cron_job: { label: '在定时任务中查看', view: 'cron-jobs' },
  update_cron_job: { label: '在定时任务中查看', view: 'cron-jobs' },
}

function PlatformResultCard({ title, summary, data }: { title: string; summary: string; data: Record<string, unknown> }) {
  const setActiveView = useUIStore((s) => s.setActiveView)
  const setLeftPanelOpen = useUIStore((s) => s.setLeftPanelOpen)
  const setLeftPanelTab = useUIStore((s) => s.setLeftPanelTab)
  const ok = data.status === 'ok'
  const tool = String(data.tool || '')
  const error = data.error as string | undefined
  const result = data.result
  const goto = ok ? RESULT_GOTO[tool] : undefined

  const handleGoto = () => {
    if (!goto) return
    if (goto.view) setActiveView(goto.view)
    else {
      // 数据集/模型/工具/Agent 都在左侧资源面板的分区里
      setLeftPanelOpen(true)
      setLeftPanelTab('resources')
    }
  }

  return (
    <Card className={ok ? 'border-maia-card-green bg-maia-card-green' : 'border-maia-danger bg-maia-danger-bg'}>
      <CardHeader>
        <div className="flex items-center gap-2">
          {ok
            ? <CheckCircle2 className="h-4 w-4 text-emerald-500" />
            : <XCircle className="h-4 w-4 text-maia-danger" />}
          <span className="text-[13px] font-medium">{title}</span>
          <Badge variant={ok ? 'success' : 'danger'}>{ok ? '成功' : '失败'}</Badge>
        </div>
      </CardHeader>
      <CardBody>
        {summary && <p className="text-[13px] text-maia-text-secondary mb-2">{summary}</p>}
        {tool && (
          <div className="flex items-center gap-1.5 mb-2">
            <span className="text-[12px] text-maia-text-muted">工具</span>
            <code className="text-[12px] font-mono text-maia-accent">{tool}</code>
          </div>
        )}
        {error && <p className="text-[13px] text-maia-danger mb-2">{error}</p>}
        {ok && result != null && (
          <details className="mb-2">
            <summary className="text-[12px] text-maia-text-muted cursor-pointer hover:text-maia-text">执行回执</summary>
            <pre className="mt-1 p-2 rounded bg-maia-surface border border-maia-border text-[12px] font-mono leading-[20px] max-h-[160px] overflow-auto whitespace-pre-wrap">
              {JSON.stringify(result, null, 2)}
            </pre>
          </details>
        )}
        {goto && (
          <Button size="sm" variant="outline" className="text-[13px]" onClick={handleGoto}>
            {goto.label} <ArrowRight className="h-3 w-3" />
          </Button>
        )}
      </CardBody>
    </Card>
  )
}
