import type { ReactNode } from 'react'
import { ChevronRight, CircleHelp, SlidersHorizontal } from 'lucide-react'
import type { AgentGovernanceMeta, ToolGovernanceMeta, Trust } from '@/types/resources'
import { Field, Hint, NumberField, Strings } from './ManagementFields'
import { chip, field } from './management-style'

type Props<T> = { value: T; onChange?: (value: T) => void }
const columns = 'grid gap-4 grid-cols-[repeat(auto-fit,minmax(min(215px,100%),1fr))]'
const note = 'text-[11px] leading-relaxed text-maia-text-muted'
const warning = 'text-xs leading-relaxed text-maia-warning'
const effect = {
  unknown: ['不确定', '尚未确认，自动调试最多一轮，复用进程不可用时不会自动改为单次执行。'],
  none: ['只读或计算', '不会改变外部状态，可在上限内多轮自动调试。'],
  idempotent: ['重复不叠加', '会写入，相同请求重复执行仍得到同一效果，例如设置目标值。自动调试最多一轮。'],
  non_idempotent: ['重复会叠加', '重复发送可能多执行一次操作。只允许通过授权的工具网关调用。'],
} as const

function Panel({
  title,
  summary,
  readonly,
  children,
}: {
  title: string
  summary: string
  readonly: boolean
  children: ReactNode
}) {
  return (
    <details className="group/panel shrink-0 max-h-[48%] overflow-auto border-b border-maia-border bg-maia-sidebar text-xs text-maia-text">
      <summary className="flex cursor-pointer items-center gap-2 px-4 py-2 hover:bg-maia-sidebar-hover">
        <ChevronRight size={14} className="shrink-0 group-open/panel:rotate-90" />
        <SlidersHorizontal size={14} className="shrink-0 text-maia-accent" />
        <strong className="shrink-0">{title}</strong>
        <span className="truncate text-maia-text-muted" title={summary}>
          {summary}
        </span>
        <span className="ml-auto shrink-0 text-maia-text-muted">{readonly ? '只读' : '随规范保存'}</span>
      </summary>
      <fieldset disabled={readonly} className="min-w-0 space-y-3 px-4 pb-3 pt-1">
        {children}
      </fieldset>
    </details>
  )
}

function Choices<T extends string>({
  label,
  hint,
  options,
  value,
  onChange,
}: {
  label: string
  hint: string
  options: Record<T, readonly [string, string]>
  value: T
  onChange: (key: T) => void
}) {
  return (
    <div role="group" aria-label={label} className="min-w-0 space-y-1.5">
      <Hint text={hint}>
        <span
          tabIndex={0}
          className="inline-flex w-fit cursor-help items-center gap-1 text-maia-text-secondary"
        >
          {label}
          <CircleHelp size={12} />
        </span>
      </Hint>
      <div className="flex flex-wrap gap-1">
        {(Object.keys(options) as T[]).map((key) => (
          <Hint key={key} text={options[key][1]}>
            <button
              type="button"
              aria-pressed={value === key}
              onClick={() => onChange(key)}
              className="rounded-md border border-maia-border bg-maia-bg px-2 py-1.5 text-maia-text-secondary enabled:hover:border-maia-accent aria-pressed:border-maia-accent aria-pressed:bg-maia-accent-light aria-pressed:text-maia-accent"
            >
              {options[key][0]}
            </button>
          </Hint>
        ))}
      </div>
      <p className={note}>{options[value][1]}</p>
    </div>
  )
}

function modelNote(value?: boolean | null) {
  return value == null ? '模型使用未标注' : value ? '自身会调用大模型' : '自身不调用大模型'
}

function ModelNote({
  value,
  onChange,
}: {
  value?: boolean | null
  onChange: (next: boolean | null) => void
}) {
  return (
    <Choices
      label="自身调用大模型（备注）"
      hint="只说明自身运行时是否调用。用模型生成代码、下游工具调用模型都不计入。修改备注不会切换算法。"
      options={{
        unknown: ['未标注', '可选，仅供查看。旧版决策模式不会自动转成这项备注。'],
        no: ['不使用', '仅供查看。下游工具使用大模型时，工具单独标注。'],
        yes: ['会使用', '仅供查看。即使只在部分步骤或最后写总结时调用也算。'],
      }}
      value={value == null ? 'unknown' : value ? 'yes' : 'no'}
      onChange={(key) => onChange(key === 'unknown' ? null : key === 'yes')}
    />
  )
}

function Capabilities({ value, onChange }: { value: string[]; onChange: (v: string[]) => void }) {
  return (
    <div className="space-y-1">
      <Strings
        label="必需的设备能力"
        value={value}
        onChange={onChange}
        placeholder="无要求可留空，如 gpu, camera"
        hint="填写部署配置中完全一致的能力 ID，用逗号分隔。方案会合并智能体和工具的要求。"
      />
      <p className={note}>缺少任一项，方案无法启用。填写名称不会自动安装或检测设备。</p>
    </div>
  )
}

function Flag({
  checked,
  onChange,
  label,
  hint,
}: {
  checked: boolean
  onChange: (value: boolean) => void
  label: string
  hint: string
}) {
  return (
    <label className="flex cursor-pointer items-start gap-2" title={hint}>
      <input
        type="checkbox"
        className="mt-0.5 shrink-0 accent-maia-accent"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span>
        {label}
        <span className={'mt-1 block ' + note}>{hint}</span>
      </span>
    </label>
  )
}

function Approval({ value, onChange }: { value: Trust; onChange: (next: Trust) => void }) {
  return (
    <Flag
      label="使用已签审的特殊导入权限"
      checked={value === 'trusted_boundary'}
      onChange={(yes) => onChange(yes ? 'trusted_boundary' : 'standard')}
      hint="仅限管理员已批准的代码版本。勾选不会授予权限，缺少匹配记录时将被拒绝。"
    />
  )
}

export function AgentGovernance({
  value: v,
  onChange,
  webService = false,
}: Props<AgentGovernanceMeta> & { webService?: boolean }) {
  const update = (patch: Partial<AgentGovernanceMeta>) => onChange?.({ ...v, ...patch })
  const http = v.access_mode === 'http' || v.allowed_http
  const flags = [
    v.lifecycle === 'resident' && '要求常驻',
    http && 'HTTP 需求',
    v.trust_level === 'trusted_boundary' && '需签审',
  ].filter(Boolean)
  return (
    <Panel
      title="运行配置"
      readonly={!onChange}
      summary={[modelNote(v.uses_llm), ...flags, v.capabilities_required.join('、')]
        .filter(Boolean)
        .join(' · ')}
    >
      <div className={columns}>
        <ModelNote value={v.uses_llm} onChange={(uses_llm) => update({ uses_llm })} />
        <Capabilities
          value={v.capabilities_required}
          onChange={(capabilities_required) => update({ capabilities_required })}
        />
      </div>
      <p className={note}>板端按部署服务表决定是否常驻。常驻智能体需自行清除上次任务的数据。</p>
      <details open={webService || flags.length > 0} className="space-y-3 border-t border-maia-border pt-2">
        <summary className="cursor-pointer text-maia-text-secondary">特殊运行要求</summary>
        <div className={columns}>
          <Flag
            label="必须作为常驻服务运行"
            checked={v.lifecycle === 'resident'}
            onChange={(yes) => update({ lifecycle: yes ? 'resident' : 'on_demand' })}
            hint="仅声明前提。需在方案装配的部署配置中登记服务。未勾选时仍可由部署方设为常驻。"
          />
          <Flag
            label={webService ? '声明板端 HTTP 服务需求' : '额外提供 HTTP 接口'}
            checked={v.allowed_http}
            onChange={(yes) => update({ access_mode: yes ? 'http' : 'bus', allowed_http: yes })}
            hint="仅指接受外部请求。板端需要常驻服务、部署许可、签审与全局开关。内部通信仍可使用。"
          />
          <Approval value={v.trust_level} onChange={(trust_level) => update({ trust_level })} />
        </div>
        {(webService || v.access_mode === 'http') && !v.allowed_http && (
          <p className={warning}>
            当前类型或旧配置会启动 HTTP 服务。请声明需求并在部署中授权，否则板端将拒绝启动。
            {onChange && !webService && (
              <button type="button" className="ml-1 underline" onClick={() => update({ access_mode: 'bus' })}>
                取消旧 HTTP 接入
              </button>
            )}
          </p>
        )}
        {!webService && v.allowed_http && v.access_mode === 'bus' && (
          <p className={warning}>
            旧配置只申请了 HTTP 许可，尚未选择提供接口。
            {onChange && (
              <button
                type="button"
                className="ml-1 underline"
                onClick={() => update({ access_mode: 'http' })}
              >
                同时启用接口
              </button>
            )}
          </p>
        )}
      </details>
    </Panel>
  )
}

export function ToolGovernance({
  value: v,
  onChange,
  restricted,
}: Props<ToolGovernanceMeta> & { restricted: boolean }) {
  const update = (patch: Partial<ToolGovernanceMeta>) => {
    const next = { ...v, ...patch }
    if (!['none', 'idempotent'].includes(next.side_effect)) next.retry_policy = 'never'
    onChange?.(next)
  }
  const worker = v.execution_mode === 'worker'
  const special = v.allowed_callers.length > 0 || v.trust_level === 'trusted_boundary'
  return (
    <Panel
      title="执行配置"
      readonly={!onChange}
      summary={[
        effect[v.side_effect][0],
        !restricted && (worker && v.trust_level === 'standard' ? '工作台优先复用' : '单次启动'),
        '板端并发 ' + v.concurrency_limit,
        restricted ? '仅限网关' : v.side_effect !== 'none' ? '调试限一轮' : '',
        modelNote(v.uses_llm),
      ]
        .filter(Boolean)
        .join(' · ')}
    >
      <Choices
        label="执行后会改变外部数据吗？"
        hint="副作用会影响调试、回退和授权。按工具的真实行为填写。"
        options={effect}
        value={v.side_effect}
        onChange={(side_effect) => update({ side_effect })}
      />
      <div className={columns}>
        {!restricted && v.trust_level === 'standard' && (
          <Choices
            label="工作台执行方式"
            hint="仅影响有工具运行环境的智能体。板端网关仍逐次启动进程。"
            options={{
              one_shot: ['每次启动', '每次调用独立执行，结束后关闭工具进程。'],
              worker: ['优先复用进程', '适合重复加载模型的工具。仅适用于支持复用的工作台智能体。'],
            }}
            value={v.execution_mode}
            onChange={(execution_mode) => update({ execution_mode })}
          />
        )}
        <div className="space-y-1">
          <NumberField
            label="板端并发上限"
            min={1}
            value={v.concurrency_limit}
            hint="同一网关同时执行此工具的最大调用数，超出后等待。不会改变任务并发数。"
            onChange={(concurrency_limit) => update({ concurrency_limit })}
          />
          <p className={note}>仅限板端工具网关。板端每次调用独立启动。</p>
        </div>
        <Capabilities
          value={v.requires_capabilities}
          onChange={(requires_capabilities) => update({ requires_capabilities })}
        />
        <ModelNote value={v.uses_llm} onChange={(uses_llm) => update({ uses_llm })} />
      </div>
      {restricted && <p className={warning}>此工具需部署授权后经网关调用。工作台不能直接执行或自动调试。</p>}
      {worker && v.trust_level === 'trusted_boundary' && (
        <p className={warning}>使用签审导入权限的工具无法复用普通工作进程。</p>
      )}
      {worker && !restricted && v.trust_level === 'standard' && v.side_effect !== 'unknown' && (
        <Flag
          label="确认请求尚未发出时，允许改用单次执行"
          hint="仅在复用进程无法派发时生效。超时、丢失回复和结果未知都不会自动重发。"
          checked={v.retry_policy === 'before_dispatch'}
          onChange={(yes) => update({ retry_policy: yes ? 'before_dispatch' : 'never' })}
        />
      )}
      <details className="space-y-3 border-t border-maia-border pt-2" open={special}>
        <summary className="cursor-pointer text-maia-text-secondary">
          特殊访问限制{special && ' · 已声明'}
        </summary>
        <div className={columns}>
          <Strings
            label="仅允许以下智能体 ID"
            value={v.allowed_callers}
            placeholder="普通工具留空，在方案中选用"
            hint="跨方案的额外限制。非空时还需部署授权和签审。留空不会放开方案权限。"
            onChange={(allowed_callers) => update({ allowed_callers })}
          />
          <Approval value={v.trust_level} onChange={(trust_level) => update({ trust_level })} />
        </div>
      </details>
      {!onChange && (
        <p className={note}>
          自动调试上限 ·{' '}
          {restricted
            ? '禁止直接调试'
            : v.side_effect !== 'none'
              ? '1 轮'
              : v.max_debug_rounds
                ? v.max_debug_rounds + ' 轮，受系统上限约束'
                : '跟随系统设置'}
        </p>
      )}
    </Panel>
  )
}

export function DebugSettings({
  value: v,
  onChange,
  systemLimit,
  pending,
  blocked,
}: Props<ToolGovernanceMeta> & { systemLimit?: number; pending: boolean; blocked: boolean }) {
  const limit =
    v.side_effect !== 'none' ? 1 : Math.min(v.max_debug_rounds ?? Infinity, systemLimit ?? Infinity)
  return (
    <div className="mt-2 space-y-1.5 rounded-lg border border-maia-border bg-maia-sidebar p-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className={chip + ' text-maia-text-secondary'}>
          {blocked ? '仅限网关' : isFinite(limit) ? '预计最多 ' + limit + ' 轮' : '系统默认轮次'}
        </span>
        {systemLimit && <span className={note}>系统上限 {systemLimit} 轮</span>}
      </div>
      {!blocked && v.side_effect === 'none' && (
        <Field label="此工具的调试上限" hint="留空使用系统上限。只影响自动调试，保存后也适用于修改并调试。">
          <input
            type="number"
            className={field}
            min={1}
            placeholder="跟随系统"
            value={v.max_debug_rounds ?? ''}
            onChange={(e) =>
              onChange?.({
                ...v,
                max_debug_rounds: e.target.value ? Math.max(1, Math.trunc(Number(e.target.value))) : null,
              })
            }
          />
        </Field>
      )}
      <p className={note}>
        {blocked
          ? '此工具需要部署授权，不能直接测试。'
          : v.side_effect !== 'none'
            ? '仅确认只读或计算的工具可多轮调试。'
            : '实际轮次以启动日志为准。超时或结果未知会停止。'}
      </p>
      {pending && <p className={warning}>请先保存执行配置，再开始调试。</p>}
    </div>
  )
}
