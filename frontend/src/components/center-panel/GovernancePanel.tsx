import type { ReactNode } from 'react'
import { ChevronRight, ShieldCheck } from 'lucide-react'
import type { AgentGovernanceMeta, ToolGovernanceMeta } from '@/types/resources'
import { Field, NumberField, Select, Strings } from './ManagementFields'
import { field, grid, isolation } from './management-style'

type Props<T> = { value: T; onChange?: (value: T, error?: string) => void }
const trust = ['standard', 'trusted_boundary'] as const

function Panel({
  title,
  summary,
  readonly,
  children,
  warning,
}: {
  warning?: string
  title: string
  summary: string
  readonly: boolean
  children: ReactNode
}) {
  return (
    <details className="group shrink-0 max-h-[45%] overflow-auto border-b border-maia-border bg-maia-sidebar">
      <summary className="flex cursor-pointer items-center gap-2 px-4 py-2 text-xs text-maia-text">
        <ChevronRight size={14} className="group-open:rotate-90" />
        <ShieldCheck size={14} className="text-maia-accent" />
        <strong>{title}</strong>
        {warning && <span className="text-amber-600 dark:text-amber-400">{warning}</span>}
        <span className="truncate font-mono text-maia-text-muted">{summary}</span>
        {!readonly && <span className="ml-auto text-maia-text-muted">随规范文档保存</span>}
      </summary>
      <fieldset disabled={readonly} className={grid + ' p-4 pt-2'}>
        {children}
      </fieldset>
    </details>
  )
}

export function AgentGovernance({ value: v, onChange }: Props<AgentGovernanceMeta>) {
  const update = (patch: Partial<AgentGovernanceMeta>) => onChange?.({ ...v, ...patch })
  return (
    <Panel
      title="运行与治理配置"
      summary={[v.lifecycle, v.access_mode, v.state_isolation].join(' · ')}
      readonly={!onChange}
    >
      <Select
        label="生命周期"
        options={['resident', 'on_demand'] as const}
        value={v.lifecycle}
        onChange={(lifecycle) => update({ lifecycle })}
      />
      <Select
        label="接入方式"
        options={['bus', 'http'] as const}
        value={v.access_mode}
        onChange={(access_mode) => update({ access_mode })}
      />
      <Select
        label="决策模式"
        options={['rule', 'llm', 'hybrid'] as const}
        value={v.decision_mode}
        onChange={(decision_mode) => update({ decision_mode })}
      />
      <Select
        label="状态隔离"
        options={isolation}
        value={v.state_isolation}
        onChange={(state_isolation) => update({ state_isolation })}
      />
      <Select
        label="信任级别"
        options={trust}
        value={v.trust_level}
        onChange={(trust_level) => update({ trust_level })}
      />
      <Strings
        label="所需能力"
        value={v.capabilities_required}
        onChange={(capabilities_required) => update({ capabilities_required })}
      />
      <label className="flex items-center gap-2 text-xs text-maia-text">
        <input
          type="checkbox"
          checked={v.allowed_http}
          onChange={(e) => update({ allowed_http: e.target.checked })}
        />
        申请 HTTP 服务权限
      </label>
    </Panel>
  )
}

export function ToolGovernance({ value: v, onChange }: Props<ToolGovernanceMeta>) {
  const update = (patch: Partial<ToolGovernanceMeta>) => {
    const next = { ...v, ...patch }
    if (!['none', 'idempotent'].includes(next.side_effect)) next.retry_policy = 'never'
    onChange?.(next)
  }
  return (
    <Panel title="执行与治理配置" readonly={!onChange}
      warning={v.side_effect !== 'none' ? '自动调试限一轮' : undefined}
      summary={[v.execution_mode, v.side_effect, v.trust_level].join(' · ')}>
      <Select label="执行方式" options={['one_shot', 'worker'] as const} value={v.execution_mode}
        onChange={execution_mode => update({ execution_mode })} />
      <NumberField label="并发上限" min={1} value={v.concurrency_limit}
        onChange={concurrency_limit => update({ concurrency_limit })} />
      <Select label="副作用" options={['none','idempotent','non_idempotent','unknown'] as const}
        value={v.side_effect} onChange={side_effect => update({ side_effect })} />
      <Select label="重试条件" options={['none','idempotent'].includes(v.side_effect)
        ? ['never','before_dispatch'] as const : ['never'] as const}
        value={v.retry_policy} onChange={retry_policy => update({ retry_policy })} />
      <Select label="信任级别" options={trust} value={v.trust_level}
        onChange={trust_level => update({ trust_level })} />
      <Strings label="允许的 Agent ID（仍需部署批准）" value={v.allowed_callers}
        onChange={allowed_callers => update({ allowed_callers })} />
      <Strings label="所需能力" value={v.requires_capabilities}
        onChange={requires_capabilities => update({ requires_capabilities })} />
      <Field label="最多调试轮次">
        <input type="number" className={field} min={1} value={v.max_debug_rounds ?? ''}
          placeholder="默认" onChange={e => update({ max_debug_rounds: e.target.value
            ? Math.max(1, Math.trunc(Number(e.target.value))) : null })} />
      </Field>
    </Panel>
  )
}
