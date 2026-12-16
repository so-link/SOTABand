import { isControlledTool } from '@/services/api/tool'
import type { ReactNode } from 'react'
import { ChevronRight, ShieldCheck } from 'lucide-react'
import type { AgentGovernanceMeta, ToolGovernanceMeta } from '@/types/resources'
import { Field, NumberField, Select, Strings } from './ManagementFields'
import { field, grid, isolation, risks, parseObject } from './management-style'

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
      summary={[v.lifecycle, v.access_mode, v.boundary_role].join(' · ')}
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
        options={['bus', 'http', 'boundary'] as const}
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
        label="边界角色"
        options={['none', 'dog_coordinator', 'cloud_gateway', 'local_trigger'] as const}
        value={v.boundary_role}
        onChange={(boundary_role) => update({ boundary_role })}
      />
      <Select
        label="信任级别"
        options={trust}
        value={v.trust_level}
        onChange={(trust_level) => update({ trust_level })}
      />
      <Strings
        label="必需设备能力"
        value={v.capabilities_required}
        onChange={(capabilities_required) => update({ capabilities_required })}
      />
      <label className="flex items-center gap-2 text-xs text-maia-text">
        <input
          type="checkbox"
          checked={v.allowed_http}
          onChange={(e) => update({ allowed_http: e.target.checked })}
        />
        允许 HTTP 服务
      </label>
    </Panel>
  )
}

export function ToolGovernance({
  value: v,
  onChange,
  draft,
}: {
  value: ToolGovernanceMeta
  onChange?: (value: ToolGovernanceMeta, error?: string, boundsDraft?: string) => void
  draft?: string | null
}) {
  const raw = draft ?? JSON.stringify(v.param_bounds, null, 2)
  const error = '参数边界须为有效的 JSON 对象'
  const update = (patch: Partial<ToolGovernanceMeta>) =>
    onChange?.({ ...v, ...patch }, parseObject(raw) ? '' : error)
  const mandatory = ['R1', 'R2'].includes(v.risk_level)
  return (
    <Panel
      title="分级与安全治理"
      warning={isControlledTool(v) ? '工作台调试未经过板端 ToolGateway，可能触发实际操作' : undefined}
      summary={[v.risk_level, v.tool_class, v.trust_level].join(' · ')}
      readonly={!onChange}
    >
      <Select
        label="工具分类"
        options={['software', 'heavy_compute', 'hardware_exclusive'] as const}
        value={v.tool_class}
        onChange={(tool_class) => update({ tool_class, retryable: tool_class === 'software' && v.retryable })}
      />
      <Select
        label="风险级别"
        options={[...risks, 'SAFE'] as const}
        value={v.risk_level}
        onChange={(risk_level) =>
          update({ risk_level, requires_authority: ['R1', 'R2'].includes(risk_level), retryable: false })
        }
      />
      <Select
        label="信任级别"
        options={trust}
        value={v.trust_level}
        onChange={(trust_level) => update({ trust_level })}
      />
      <Strings
        label="允许调用方"
        value={v.allowed_callers}
        onChange={(allowed_callers) => update({ allowed_callers })}
      />
      <Strings
        label="必需设备能力"
        value={v.requires_capabilities}
        onChange={(requires_capabilities) => update({ requires_capabilities })}
      />
      <NumberField
        label="冷却时间（毫秒）"
        value={v.cooldown_ms}
        onChange={(cooldown_ms) => update({ cooldown_ms })}
      />
      <NumberField
        label="每分钟次数上限"
        value={v.rate_limit_per_min}
        onChange={(rate_limit_per_min) => update({ rate_limit_per_min })}
      />
      <div className="flex gap-3 items-center text-xs text-maia-text">
        <label>
          <input
            type="checkbox"
            checked={v.retryable}
            onChange={(e) => update({ retryable: e.target.checked })}
          />{' '}
          可重试
        </label>
        <label>
          <input
            type="checkbox"
            disabled={mandatory || v.risk_level === 'SAFE'}
            checked={v.requires_authority}
            onChange={(e) => update({ requires_authority: e.target.checked })}
          />{' '}
          需持权
        </label>
      </div>
      <div className="col-span-full">
        <Field label="参数边界 JSON">
          <textarea
            rows={4}
            value={raw}
            className={field + ' font-mono'}
            aria-invalid={!parseObject(raw)}
            onChange={(e) => {
              const text = e.target.value
              const parsed = parseObject(text)
              onChange?.({ ...v, param_bounds: parsed ?? v.param_bounds }, parsed ? '' : error, text)
            }}
          />
          {!parseObject(raw) && (
            <span role="alert" className="text-maia-danger">
              {error}
            </span>
          )}
        </Field>
      </div>
    </Panel>
  )
}
