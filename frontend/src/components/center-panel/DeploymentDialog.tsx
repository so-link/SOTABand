import { useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { Download, Plus, Server, Trash2, X } from 'lucide-react'
import { schemeApi } from '@/services/api/scheme'
import { useResourceStore } from '@/stores/resource-store'
import { useSchemeStore } from '@/stores/scheme-store'
import type { DeploymentReport, DeploymentView, ServiceDeclaration } from '@/types/scheme'
import { Field, Hint, Strings } from './ManagementFields'
import { action, chip, field, primary } from './management-style'

function download(report: DeploymentReport) {
  const link = document.createElement('a')
  link.download = 'deployment.json'
  link.href = URL.createObjectURL(
    new Blob([JSON.stringify(report.document, null, 2) + '\n'], { type: 'application/json' }),
  )
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}

export function DeploymentDialog({ deployment }: { deployment: DeploymentView }) {
  const { capabilities, draft } = useSchemeStore()
  const agents = useResourceStore((s) => s.agentResources)
  const [services, setServices] = useState(deployment.services)
  const [caps, setCaps] = useState(capabilities)
  const [pending, setPending] = useState(false)
  const [report, setReport] = useState<DeploymentReport | null>(null)
  const [error, setError] = useState('')
  const canEdit = Boolean(deployment.revision)
  const available = agents.filter(
    (a) =>
      !services.some((s) => s.agent_id === a.id) &&
      /^[a-zA-Z0-9_-]+$/.test(a.id) &&
      !['interactive-agent', 'interactive_agent'].includes(a.id),
  )
  const validDraft =
    draft &&
    /^[\p{L}\p{N}_-]+$/u.test(draft.scheme_id) &&
    ('nodes' in draft || (Object.keys(draft.roles).length > 0 &&
    Object.values(draft.roles).every((r) => r.agent_id)))
  const [includeDraft, setIncludeDraft] = useState(true)
  function resetReport() {
    setReport(null)
    setError('')
  }
  function change(next: ServiceDeclaration[]) {
    resetReport()
    setServices(next)
  }
  function add() {
    const candidate = available.find((a) => a.governance?.lifecycle === 'resident') ?? available[0]
    if (!candidate) return
    change([
      ...services,
      { service_id: candidate.id, agent_id: candidate.id, critical: false, allowed_http: false },
    ])
  }
  async function preview() {
    if (!deployment.revision || pending) return
    setPending(true)
    resetReport()
    try {
      setReport(
        await schemeApi.preview({
          revision: deployment.revision,
          services,
          capabilities: caps,
          scheme: validDraft && includeDraft ? draft : undefined,
        }),
      )
    } catch (e) {
      setError(e instanceof Error ? e.message : '预检失败，请检查各项配置。')
    } finally {
      setPending(false)
    }
  }

  return (
    <Dialog.Root
      onOpenChange={(open) => {
        if (open) resetReport()
      }}
    >
      <Dialog.Trigger className={action} title="查看设备能力与常驻服务，管理员可预检并导出配置">
        <Server size={14} />
        部署配置
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-[100] bg-black/35" />
        <Dialog.Content className="fixed left-1/2 top-1/2 z-[101] flex max-h-[90dvh] w-[min(680px,94vw)] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border border-maia-border bg-maia-bg text-xs text-maia-text shadow-xl">
          <div className="flex items-center gap-2 border-b border-maia-border px-5 py-3">
            <Server size={16} className="text-maia-accent" />
            <Dialog.Title className="text-sm font-semibold">部署配置</Dialog.Title>
            <span className={chip}>{deployment.deployment_id}</span>
            <span className="text-maia-text-muted">
              {!deployment.configured ? '未发现部署文件' : '发布目录'}
            </span>
            <Dialog.Close aria-label="关闭部署配置" className={action + ' ml-auto'}>
              <X size={16} />
            </Dialog.Close>
          </div>
          <div className="space-y-4 overflow-y-auto p-5">
            <Dialog.Description className="leading-relaxed text-maia-text-secondary">
              {canEdit
                ? '草稿不会覆盖发布目录。导出的 deployment.json 需随资源和方案一起发布，在板端重新加载后生效。现有后台工具权限与授权规则会保留。'
                : '这里只读展示当前可见的服务声明。请联系管理员变更部署，实时状态见任务监控。'}
            </Dialog.Description>
            {deployment.path && (
              <div className="break-all text-maia-text-muted">
                工作台读取位置 · <code>{deployment.path}</code>
              </div>
            )}
            <fieldset disabled={!canEdit || pending} className="min-w-0 space-y-4">
              <Strings
                label="设备具备的能力"
                value={caps}
                placeholder="例如 gpu, camera，留空表示未声明"
                hint="只填写设备实际具备的能力，区分大小写。平台按名称与资源要求逐一核对。"
                onChange={(next) => {
                  resetReport()
                  setCaps(next)
                }}
              />
              <div>
                <div className="flex items-center gap-2">
                  <h3 className="font-medium">常驻服务 · {services.length}</h3>
                  <Hint text="板端启动时会启动全部已登记服务。一个智能体只能登记一次，多个方案可以共用。" />
                  {canEdit && (
                    <button className={action + ' ml-auto'} disabled={!available.length} onClick={add}>
                      <Plus size={14} />
                      添加服务
                    </button>
                  )}
                </div>
                {!services.length && (
                  <p className="mt-2 rounded-lg border border-dashed border-maia-border p-4 text-maia-text-muted">
                    暂无常驻服务。未登记的普通角色随任务启动和停止。
                  </p>
                )}
                {services.map((s, i) => {
                  const fixed = deployment.services.some(
                    (original) => original.service_id === s.service_id && original.agent_id === s.agent_id,
                  )
                  function patch(part: Partial<ServiceDeclaration>) {
                    change(services.map((item, j) => (j === i ? { ...item, ...part } : item)))
                  }
                  const agent = agents.find((a) => a.id === s.agent_id)
                  return (
                    <div
                      key={i}
                      className="mt-2 space-y-2 rounded-lg border border-maia-border bg-maia-surface p-3"
                    >
                      <div className="flex flex-wrap items-end gap-3">
                        <div className="min-w-0 flex-[2_1_190px]">
                          <Field
                            label="常驻智能体"
                            hint="板端启动时就运行这个智能体。多个方案绑定同一个智能体时共享该服务进程。"
                          >
                            <select
                              className={field}
                              disabled={fixed}
                              value={s.agent_id}
                              onChange={(e) =>
                                patch({
                                  agent_id: e.target.value,
                                  service_id: s.service_id === s.agent_id ? e.target.value : s.service_id,
                                  allowed_http: false,
                                })
                              }
                            >
                              <option value={s.agent_id}>
                                {agent?.name ?? '当前不可见'} · {s.agent_id}
                              </option>
                              {available.map((a) => (
                                <option key={a.id} value={a.id}>
                                  {a.name} · {a.id}
                                </option>
                              ))}
                            </select>
                          </Field>
                        </div>
                        <div className="min-w-0 flex-[1_1_140px]">
                          <Field
                            label="服务 ID"
                            hint="方案的额外依赖引用此 ID。已发布 ID 与智能体的对应关系不可直接替换。"
                          >
                            <input
                              className={field}
                              disabled={fixed}
                              value={s.service_id}
                              onChange={(e) => patch({ service_id: e.target.value.trim() })}
                            />
                          </Field>
                        </div>
                        {canEdit && (
                          <button
                            className={action + ' text-maia-danger'}
                            title="从草稿移除服务"
                            onClick={() => change(services.filter((_, j) => i !== j))}
                          >
                            <Trash2 size={15} />
                          </button>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-maia-text-secondary">
                        <label
                          title="服务异常退出时，所有正在执行的任务都会被取消。"
                          className="flex items-center gap-1.5"
                        >
                          <input
                            type="checkbox"
                            checked={s.critical}
                            onChange={(e) => patch({ critical: e.target.checked })}
                          />
                          所有任务都依赖
                        </label>
                        {(agent?.governance?.allowed_http || s.allowed_http) && (
                          <label
                            title="还需要智能体申请、独立签审与板端全局开关。"
                            className="flex items-center gap-1.5"
                          >
                            <input
                              type="checkbox"
                              checked={s.allowed_http}
                              onChange={(e) => patch({ allowed_http: e.target.checked })}
                            />
                            部署允许 HTTP 服务
                          </label>
                        )}
                      </div>
                    </div>
                  )
                })}
              </div>
              {canEdit && (
                <label className="flex items-center gap-2 text-maia-text-secondary">
                  <input
                    type="checkbox"
                    checked={Boolean(validDraft && includeDraft)}
                    disabled={!validDraft}
                    onChange={(e) => {
                      resetReport()
                      setIncludeDraft(e.target.checked)
                    }}
                  />
                  {validDraft
                    ? '将当前草稿纳入预检，同 ID 的已启用方案按草稿检查'
                    : '仅预检已启用方案。填写方案 ID 并绑定角色后可加入草稿。'}
                </label>
              )}
            </fieldset>
            {error && (
              <p role="alert" className="text-maia-danger">
                {error}
              </p>
            )}
            {report && (
              <div role="status" className="space-y-1.5 rounded-lg bg-maia-sidebar p-3 leading-relaxed">
                <strong>{report.errors.length ? '方案与草稿不匹配' : '配置结构与方案检查通过'}</strong>
                {report.errors.map((msg, i) => (
                  <p key={i} className="text-maia-danger">
                    {msg}
                  </p>
                ))}
                {report.warnings.map((msg) => (
                  <p key={msg} className="text-maia-warning">
                    {msg}
                  </p>
                ))}
                <p className="text-maia-text-muted">
                  预检不验证实际硬件、发布代码或签审摘要。请核对提示后再部署。
                </p>
                <details>
                  <summary className="cursor-pointer">查看部署文件</summary>
                  <pre className="mt-2 overflow-auto text-[11px]">
                    {JSON.stringify(report.document, null, 2)}
                  </pre>
                </details>
              </div>
            )}
          </div>
          {canEdit && (
            <div className="flex flex-wrap items-center justify-end gap-2 border-t border-maia-border bg-maia-surface px-5 py-3">
              <button
                type="button"
                disabled={pending}
                className={action + ' mr-auto'}
                title="丢弃本次部署修改，重新使用工作台读到的配置"
                onClick={() => {
                  change(deployment.services)
                  setCaps(capabilities)
                }}
              >
                还原草稿
              </button>
              <button
                className={action + ' border border-maia-border'}
                disabled={pending}
                onClick={() => void preview()}
              >
                {pending ? '检查中…' : '部署预检'}
              </button>
              <button
                className={primary}
                disabled={!report || report.errors.length > 0}
                onClick={() => report && download(report)}
              >
                <Download size={14} />
                导出配置
              </button>
            </div>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
