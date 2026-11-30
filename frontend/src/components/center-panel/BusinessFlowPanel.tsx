import { AlertTriangle, FileText, Globe, Sparkles, Wrench, X } from 'lucide-react'
import type { BusinessFlowCall, BusinessFlowGraph, BusinessFlowIO } from '@/types/business-flow'

function callIcon(kind: string) {
  if (kind === 'api') return Globe
  if (kind === 'llm') return Sparkles
  if (kind === 'file') return FileText
  return Wrench
}

function callLabel(kind: string) {
  if (kind === 'api') return 'API'
  if (kind === 'llm') return '大模型'
  if (kind === 'file') return '文件'
  return '工具'
}

function IoRow({ label, items }: { label: string; items: BusinessFlowIO[] }) {
  return (
    <div className="rounded border border-maia-border bg-maia-bg px-2.5 py-1.5">
      <span className="text-[11px] text-maia-text-muted">{label}</span>
      {items.length === 0 ? (
        <span className="ml-2 text-[11px] text-maia-text-muted">未在规范中声明</span>
      ) : (
        <div className="mt-1 flex flex-wrap gap-1">
          {items.map((it) => (
            <span key={it.name}
              className="rounded border border-maia-border bg-maia-surface px-1.5 py-0.5 text-[11px] text-maia-text-secondary"
              title={it.desc || ''}>
              {it.name}{it.type ? `: ${it.type}` : ''}{it.required === '是' ? ' *' : ''}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

function CallChips({ calls }: { calls: BusinessFlowCall[] }) {
  if (!calls.length) return null
  return (
    <div className="mt-1 flex flex-wrap gap-1">
      {calls.map((c, i) => {
        const Icon = callIcon(c.kind)
        return (
          <span key={`${c.kind}-${c.label}-${i}`}
            className="inline-flex items-center gap-1 rounded border border-dashed border-maia-border px-1.5 py-0.5 text-[11px] text-maia-text-muted"
            title={c.detail || ''}>
            <Icon className="h-3 w-3" />
            {callLabel(c.kind)}: {c.label}
          </span>
        )
      })}
    </div>
  )
}

export function BusinessFlowPanel({
  graph, busy, onClose, full = false,
}: {
  graph: BusinessFlowGraph | null
  busy: boolean
  onClose: () => void
  full?: boolean
}) {
  const inputs = graph?.inputs || []
  const outputs = graph?.outputs || []
  const steps = graph?.steps || []
  const calls = graph?.calls || []
  const errors = graph?.errors || []

  return (
    <div className={full
      ? 'h-full flex flex-col rounded-lg border border-maia-border bg-maia-surface p-3'
      : 'mt-2 rounded-lg border border-maia-border bg-maia-surface p-3 shrink-0'}>
      <div className="flex items-start justify-between gap-2 mb-2">
        <div className="min-w-0 flex-1">
          <div className="text-[12px] font-medium text-maia-text-secondary">业务流程图</div>
          {graph?.title ? (
            <p className="mt-1 text-[11px] leading-[18px] text-maia-text-muted whitespace-pre-wrap break-words">
              {graph.title}
            </p>
          ) : null}
        </div>
        <button className="shrink-0 mt-0.5" onClick={onClose} title="收起流程图">
          <X className="h-3 w-3 text-maia-text-muted" />
        </button>
      </div>

      {busy && <p className="text-[12px] text-maia-text-muted py-1">生成中…</p>}

      {!busy && graph && !graph.available && (
        <p className="text-[12px] text-maia-text-muted py-1">
          {graph.reason || '无法生成业务流程图，不影响代码查看'}
        </p>
      )}

      {!busy && graph?.available && (
        <div className={full
          ? 'flex-1 min-h-0 overflow-auto pr-1 space-y-2'
          : 'max-h-72 overflow-auto pr-1 space-y-2'}>
          <IoRow label="输入" items={inputs} />

          <div className="ml-2.5 border-l border-dashed border-maia-border pl-4 space-y-2">
            {steps.map((s, i) => {
              const stepCalls = calls.filter((c) => c.step_id === s.id)
              const stepErrors = errors.filter((e) => e.step_id === s.id)
              return (
                <div key={s.id} className="relative">
                  <span className="absolute -left-[25px] top-1 flex h-5 w-5 items-center justify-center rounded-full border border-maia-accent/40 bg-maia-accent/15 text-[11px] text-maia-accent">
                    {i + 1}
                  </span>
                  <div className="rounded border border-maia-border bg-maia-bg px-2.5 py-1.5">
                    <div className="text-[12px] text-maia-text">{s.label}</div>
                    {s.detail ? (
                      <div className="mt-0.5 text-[11px] text-maia-text-muted">{s.detail}</div>
                    ) : null}
                    <CallChips calls={stepCalls} />
                    {stepErrors.map((e, k) => (
                      <div key={`${e.label}-${k}`}
                        className="mt-1 flex items-start gap-1 rounded border border-dashed border-maia-warning/40 bg-maia-warning-bg px-1.5 py-0.5 text-[11px] text-maia-warning">
                        <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                        <span>{e.label}{e.detail ? ` → ${e.detail}` : ''}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )
            })}
          </div>

          <IoRow label="输出" items={outputs} />
        </div>
      )}

      {!busy && graph?.truncated && (
        <p className="mt-1 text-[11px] text-maia-text-muted">内容较多，已截断显示。</p>
      )}
    </div>
  )
}
