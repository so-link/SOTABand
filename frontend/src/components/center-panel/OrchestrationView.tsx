import { useEffect, useState } from 'react'
import {
  ArrowRight,
  Bot,
  CheckCircle2,
  CircleAlert,
  Copy,
  GitBranch,
  Network,
  Plus,
  RefreshCw,
  Save,
  ShieldCheck,
  Trash2,
} from 'lucide-react'
import { confirmDialog } from '@/components/ui/confirm-dialog'
import { useResourceStore } from '@/stores/resource-store'
import { useSchemeStore } from '@/stores/scheme-store'
import type { CollaborationEdge, RoleBinding, TaskScheme } from '@/types/scheme'
import { Field, NumberField, Select, Strings } from './ManagementFields'
import { action, chip, field, grid, isolation, parseObject, primary, risks } from './management-style'

const section = 'space-y-3 p-4 border-b border-maia-border'
const heading = 'flex gap-2 items-center text-[13px] font-semibold text-maia-text-heading'
const box = 'space-y-2.5 p-3 bg-maia-surface border border-maia-border rounded-lg'

export function OrchestrationView() {
  const store = useSchemeStore()
  const { draft, rows, dirty, creating, busy, load, revision } = store
  useEffect(() => {
    void load()
    const resources = useResourceStore.getState()
    void resources.fetchAgentsFromApi()
    void resources.fetchToolsFromApi()
  }, [load])
  async function replaceDraft(fn: () => void) {
    if (
      !dirty ||
      (await confirmDialog({ title: '放弃未保存的方案修改？', confirmText: '放弃并继续', danger: true }))
    )
      fn()
  }
  return (
    <div
      data-testid="orchestration-view"
      className="@container flex h-full min-h-0 flex-col bg-maia-bg text-xs text-maia-text"
    >
      <header className="flex items-center gap-2 border-b border-maia-border bg-maia-surface px-4 py-3">
        <GitBranch size={16} className="text-maia-accent" />
        <strong className="text-sm">方案装配</strong>
        <span className="text-maia-text-muted">
          {rows.filter((s) => s.enabled).length} / {rows.length} 已启用
        </span>
        <button className={action + ' ml-auto'} disabled={busy} title="刷新方案" onClick={() => void load()}>
          <RefreshCw size={14} className={busy ? 'animate-spin' : ''} />
        </button>
        <button
          className={primary}
          disabled={busy}
          onClick={() => void replaceDraft(() => store.begin(false))}
        >
          <Plus size={14} />
          新建方案
        </button>
      </header>
      {store.error && (
        <div role="alert" className="whitespace-pre-wrap bg-maia-danger-bg text-maia-danger px-4 py-2">
          {store.error}
        </div>
      )}
      <div className="grid min-h-0 flex-1 overflow-auto grid-cols-1 @min-[740px]:grid-cols-[minmax(155px,21%)_minmax(330px,1fr)_minmax(205px,26%)] @min-[740px]:overflow-hidden">
        <aside className="bg-maia-sidebar border-r border-maia-border p-2 space-y-1 @min-[740px]:overflow-y-auto">
          <div className="px-2 py-2 font-medium text-maia-text-secondary">任务方案</div>
          {rows.map((s) => (
            <div
              key={s.scheme_id}
              className={`w-full rounded-lg border p-2.5 text-left ${!creating && draft?.scheme_id === s.scheme_id ? 'bg-maia-accent-light border-maia-accent/60' : 'border-transparent hover:bg-maia-sidebar-hover'}`}
            >
              <button
                disabled={busy}
                className="w-full text-left space-y-2"
                onClick={() => void replaceDraft(() => void store.open(s.scheme_id))}
              >
                <div className="flex items-center gap-2">
                  {s.validation.valid ? (
                    <CheckCircle2 className="text-maia-success shrink-0" size={14} />
                  ) : (
                    <CircleAlert size={14} className="text-maia-warning shrink-0" />
                  )}
                  <strong className="truncate">{s.name || s.scheme_id}</strong>
                  <span className="ml-auto text-maia-text-muted">v{s.version}</span>
                </div>
                <div className="flex flex-wrap gap-1">
                  <span className={chip + (s.enabled ? ' text-maia-success' : ' text-maia-text-muted')}>
                    {s.enabled ? '已启用' : '已停用'}
                  </span>
                  {s.trigger_types.map((t) => (
                    <span key={t} className={chip + ' text-maia-text-secondary break-all'}>
                      {t}
                    </span>
                  ))}
                </div>
              </button>
              <div className="flex gap-2 justify-between items-center mt-2 text-maia-text-muted">
                <span>
                  {s.role_count} 个角色 · {s.edge_count} 条边
                </span>
                <button
                  type="button"
                  role="switch"
                  aria-checked={s.enabled}
                  aria-label={'启停方案 ' + s.scheme_id}
                  title={dirty ? '请先保存修改' : s.enabled ? '停用方案' : '启用方案'}
                  disabled={dirty || busy}
                  onClick={() => void store.toggleRow(s)}
                  className={
                    'rounded-full w-7 h-4 shrink-0 p-0.5 disabled:opacity-50 ' +
                    (s.enabled ? 'bg-maia-accent' : 'bg-maia-text-muted/40')
                  }
                >
                  <span
                    className={'block size-3 rounded-full bg-white ' + (s.enabled ? 'translate-x-3' : '')}
                  />
                </button>
              </div>
            </div>
          ))}
          {!rows.length && !busy && <p className="p-2 text-maia-text-muted">暂无已保存的方案</p>}
        </aside>
        {draft ? (
          <Assembly key={revision} s={draft} />
        ) : (
          <div className="col-span-full @min-[740px]:col-span-2 flex flex-col items-center justify-center gap-3 py-12">
            <Network className="text-maia-accent" size={32} />
            <h2 className="text-sm font-medium">从触发类型开始装配方案</h2>
            <p className="text-maia-text-muted">绑定已注册的 Agent 和工具，再配置允许的协作方向。</p>
            <button className={primary} disabled={busy} onClick={() => store.begin(false)}>
              新建方案
            </button>
          </div>
        )}
      </div>
    </div>
  )
}

function Assembly({ s }: { s: TaskScheme }) {
  const { edit, creating, busy, dirty, run, begin, report, notice, capabilities, toggleRow } =
    useSchemeStore()
  const agents = useResourceStore((st) => st.agentResources)
  const tools = useResourceStore((st) => st.toolResources)
  const [roleName, setRoleName] = useState('')
  const policy = s.policy_ceiling
  const cooldowns =
    useSchemeStore((st) => st.cooldownDraft) ?? JSON.stringify(policy.action_cooldowns, null, 2)
  const parsed = parseObject(cooldowns)
  const invalid =
    !parsed || Object.values(parsed).some((n) => typeof n !== 'number' || !Number.isSafeInteger(n) || n < 0)
  const changePolicy = (patch: Partial<typeof policy>) => edit({ policy_ceiling: { ...policy, ...patch } })
  const names = Object.keys(s.roles)
  const canAdd = /^[\p{L}\p{N}_-]+$/u.test(roleName) && !(roleName in s.roles)
  function addRole() {
    const binding: RoleBinding = {
      agent_id: '',
      allowed_tools: [],
      max_risk_level: 'R0',
      state_isolation: 'per_mission',
      max_concurrency: 1,
      required: true,
    }
    edit({ roles: { ...s.roles, [roleName]: binding }, entry_role: s.entry_role || roleName })
    setRoleName('')
  }
  function removeRole(name: string) {
    const roles = { ...s.roles }
    delete roles[name]
    edit({
      roles,
      entry_role: s.entry_role === name ? Object.keys(roles)[0] || '' : s.entry_role,
      edges: s.edges.filter((e) => e.from_role !== name && e.to_role !== name),
    })
  }
  function roleTag(name: string) {
    const dog =
      agents.find((a) => a.id === s.roles[name]?.agent_id)?.governance?.boundary_role === 'dog_coordinator'
    return (
      <span
        className={
          chip +
          (name === s.entry_role
            ? ' text-maia-accent'
            : dog
              ? ' text-maia-success'
              : ' text-maia-text-secondary')
        }
      >
        {name === s.entry_role ? '入口 · ' : ''}
        {dog ? '狗端 · ' : ''}
        {name}
      </span>
    )
  }
  return (
    <>
      <fieldset disabled={busy} className="min-w-0 @min-[740px]:overflow-y-auto">
        <section className={section}>
          <div className={heading}>
            方案信息
            {dirty && <span className="text-maia-warning text-xs">未保存</span>}
            <button className={action + ' ml-auto'} disabled={creating || dirty} onClick={() => begin(true)}>
              <Copy size={13} />
              复制
            </button>
            <button
              className={action + ' text-maia-danger'}
              disabled={creating || s.enabled}
              title={s.enabled ? '请先停用再删除' : '删除方案'}
              onClick={async () => {
                if (
                  await confirmDialog({
                    title: '删除此方案？',
                    description: s.name || s.scheme_id,
                    danger: true,
                    confirmText: '删除',
                  })
                )
                  void run('delete')
              }}
            >
              <Trash2 size={13} />
              删除
            </button>
          </div>
          <div className={grid}>
            <Field label="方案 ID">
              <input
                className={field}
                disabled={!creating}
                placeholder="garbage"
                value={s.scheme_id}
                onChange={(e) => edit({ scheme_id: e.target.value })}
              />
            </Field>
            <Field label="名称">
              <input className={field} value={s.name} onChange={(e) => edit({ name: e.target.value })} />
            </Field>
            <Field label="版本">
              <input
                className={field}
                value={s.version}
                onChange={(e) => edit({ version: e.target.value })}
              />
            </Field>
            <Strings
              label="触发类型"
              value={s.trigger_types}
              onChange={(trigger_types) => edit({ trigger_types })}
            />
          </div>
        </section>
        <section className={section}>
          <h3 className={heading}>
            <Network size={15} />
            协作拓扑
          </h3>
          <div
            className={
              box + ' bg-[radial-gradient(var(--color-maia-border)_1px,transparent_1px)] bg-size-[12px_12px]'
            }
          >
            {s.edges.map((e, i) => (
              <div key={i} className="flex flex-wrap items-center gap-2">
                {roleTag(e.from_role)}
                <ArrowRight size={16} className="text-maia-text-muted" />
                {roleTag(e.to_role)}
                <span className="font-mono text-[11px] text-maia-text-secondary break-all">
                  {e.kind} · {(e.kind === 'rpc' ? e.methods : e.channels).join(', ')}
                </span>
              </div>
            ))}
            {names
              .filter((n) => !s.edges.some((e) => [e.from_role, e.to_role].includes(n)))
              .map((n) => (
                <span key={n} className="mr-2">
                  {roleTag(n)}
                </span>
              ))}
            {!names.length && <span className="text-maia-text-muted">添加角色后在此预览协作方向</span>}
          </div>
        </section>
        <section className={section}>
          <h3 className={heading}>
            <Bot size={15} />
            角色绑定 · {names.length}
          </h3>
          <div className="flex gap-2">
            <input
              className={field}
              aria-label="角色名"
              value={roleName}
              onChange={(e) => setRoleName(e.target.value)}
              placeholder="新角色名，如 entry 或 dog"
            />
            <button className={action} disabled={!canAdd} onClick={addRole}>
              <Plus size={14} />
              添加角色
            </button>
          </div>
          {names.map((name) => {
            const b = s.roles[name]
            const bind = (patch: Partial<RoleBinding>) =>
              edit({ roles: { ...s.roles, [name]: { ...b, ...patch } } })
            return (
              <div key={name} className={box}>
                <div className="flex items-center gap-2">
                  {roleTag(name)}
                  <label className="flex items-center gap-1.5 ml-auto">
                    <input
                      type="radio"
                      name="entry_role"
                      checked={s.entry_role === name}
                      onChange={() => edit({ entry_role: name })}
                    />
                    入口
                  </label>
                  <button className={action} title="删除角色及关联边" onClick={() => removeRole(name)}>
                    <Trash2 size={14} />
                  </button>
                </div>
                <Field label="绑定 Agent">
                  <select
                    className={field}
                    value={b.agent_id}
                    onChange={(e) => bind({ agent_id: e.target.value })}
                  >
                    <option value="">请选择 Agent</option>
                    {b.agent_id && !agents.some((a) => a.id === b.agent_id) && (
                      <option value={b.agent_id}>缺失 · {b.agent_id}</option>
                    )}
                    {agents.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.name} · {a.id}
                      </option>
                    ))}
                  </select>
                </Field>
                <div className={grid}>
                  <Select
                    label="状态隔离"
                    options={isolation}
                    value={b.state_isolation}
                    onChange={(state_isolation) => bind({ state_isolation })}
                  />
                  <Select
                    label="风险上限"
                    options={risks}
                    value={b.max_risk_level}
                    onChange={(max_risk_level) => bind({ max_risk_level })}
                  />
                </div>
                <details>
                  <summary className="cursor-pointer text-maia-text-secondary">
                    可用工具 · {b.allowed_tools.length} / {tools.length}
                  </summary>
                  <div className="mt-2 max-h-40 overflow-auto space-y-1">
                    {[...new Set([...b.allowed_tools, ...tools.map((t) => t.id)])].map((id) => {
                      const t = tools.find((row) => row.id === id)
                      return (
                        <label
                          key={id}
                          className="flex gap-2 items-center hover:bg-maia-sidebar-hover p-1 rounded"
                        >
                          <input
                            type="checkbox"
                            checked={b.allowed_tools.includes(id)}
                            onChange={(e) =>
                              bind({
                                allowed_tools: e.target.checked
                                  ? [...b.allowed_tools, id]
                                  : b.allowed_tools.filter((v) => v !== id),
                              })
                            }
                          />
                          <span className="truncate" title={id}>
                            {t?.name || id}
                          </span>
                          <span className="font-mono ml-auto">
                            {t?.governance?.risk_level || (!t ? '缺失' : 'R0')}
                          </span>
                        </label>
                      )
                    })}
                  </div>
                </details>
              </div>
            )
          })}
        </section>
        <section className={section}>
          <h3 className={heading}>
            协作边
            <button
              className={action + ' ml-auto'}
              disabled={names.length < 2}
              onClick={() =>
                edit({
                  edges: [
                    ...s.edges,
                    { from_role: names[0], to_role: names[1], kind: 'rpc', methods: [], channels: [] },
                  ],
                })
              }
            >
              <Plus size={14} />
              添加协作边
            </button>
          </h3>
          {s.edges.map((edge, i) => {
            const patch = (p: Partial<CollaborationEdge>) =>
              edit({ edges: s.edges.map((v, k) => (k === i ? { ...v, ...p } : v)) })
            return (
              <div key={i} className={box}>
                <div className="grid grid-cols-3 gap-2">
                  <Select
                    label="发起角色"
                    value={edge.from_role}
                    options={names}
                    onChange={(from_role) => patch({ from_role })}
                  />
                  <Select
                    label="目标角色"
                    value={edge.to_role}
                    options={names}
                    onChange={(to_role) => patch({ to_role })}
                  />
                  <Select
                    label="类型"
                    value={edge.kind}
                    options={['rpc', 'publish'] as const}
                    onChange={(kind) => patch({ kind })}
                  />
                </div>
                <div className="flex items-end gap-2">
                  <div className="flex-1">
                    {edge.kind === 'rpc' ? (
                      <Strings
                        label="允许的方法"
                        value={edge.methods}
                        onChange={(methods) => patch({ methods })}
                      />
                    ) : (
                      <Strings
                        label="允许的频道"
                        value={edge.channels}
                        onChange={(channels) => patch({ channels })}
                      />
                    )}
                  </div>
                  <button
                    className={action}
                    title="移除协作边"
                    onClick={() => edit({ edges: s.edges.filter((_, k) => i !== k) })}
                  >
                    <Trash2 size={14} />
                  </button>
                </div>
              </div>
            )
          })}
        </section>
      </fieldset>
      <fieldset
        disabled={busy}
        className="min-w-0 border-l border-maia-border bg-maia-sidebar @min-[740px]:overflow-y-auto"
      >
        <section className={section}>
          <h3 className={heading}>
            <ShieldCheck size={15} />
            策略上限
          </h3>
          <Select
            label="最高风险等级"
            options={risks}
            value={policy.max_risk_level}
            onChange={(max_risk_level) => changePolicy({ max_risk_level })}
          />
          <Strings
            label="禁止动作"
            value={policy.forbidden_actions}
            onChange={(forbidden_actions) => changePolicy({ forbidden_actions })}
          />
          <NumberField
            label="任务硬超时（毫秒）"
            min={1}
            value={policy.mission_timeout_ms}
            onChange={(mission_timeout_ms) => changePolicy({ mission_timeout_ms })}
          />
          <NumberField
            label="复审次数上限"
            value={policy.max_review_iterations}
            onChange={(max_review_iterations) => changePolicy({ max_review_iterations })}
          />
          <Strings
            label="依赖的基础设施角色"
            value={s.infra_deps}
            onChange={(infra_deps) => edit({ infra_deps })}
          />
          <Field label="工具冷却时间（毫秒）">
            <textarea
              className={field + ' font-mono'}
              rows={3}
              value={cooldowns}
              onChange={(e) => {
                useSchemeStore.setState({ cooldownDraft: e.target.value })
                const obj = parseObject(e.target.value)
                edit(
                  obj &&
                    Object.values(obj).every(
                      (n) => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0,
                    )
                    ? { policy_ceiling: { ...policy, action_cooldowns: obj as Record<string, number> } }
                    : {},
                )
              }}
            />
          </Field>
          {invalid && <p className="text-maia-danger">请填写工具 ID 到非负整数的 JSON 对象</p>}
          <p className="text-maia-text-muted break-all">设备能力 · {capabilities.join('、') || '未声明'}</p>
        </section>
        <section className={section}>
          <button
            className={action + ' w-full border border-maia-border'}
            disabled={invalid}
            onClick={() => void run('validate')}
          >
            <ShieldCheck size={14} />
            静态校验
          </button>
          {report && (
            <div className="space-y-2 break-words">
              <strong className={report.valid ? 'text-maia-success' : 'text-maia-danger'}>
                {report.valid ? '校验通过' : `${report.errors.length} 项未通过`}
              </strong>
              {report.errors.map((v, i) => (
                <p className="text-maia-danger" key={i}>
                  {v}
                </p>
              ))}
              {report.warnings.map((v, i) => (
                <p className="text-maia-warning" key={i}>
                  {v}
                </p>
              ))}
            </div>
          )}
          {notice && (
            <p role="status" className="text-maia-success">
              {notice}
            </p>
          )}
        </section>
        <div className="sticky bottom-0 flex gap-2 p-3 bg-maia-sidebar border-t border-maia-border">
          <button
            className={primary + ' flex-1'}
            disabled={invalid || !dirty}
            onClick={() => void run('save')}
          >
            <Save size={14} />
            保存
          </button>
          <button
            className={action + ' flex-1 border border-maia-border'}
            disabled={creating || dirty}
            title={dirty ? '先保存修改' : undefined}
            onClick={() => void toggleRow(s)}
          >
            {s.enabled ? '停用' : '启用'}
          </button>
        </div>
      </fieldset>
    </>
  )
}
