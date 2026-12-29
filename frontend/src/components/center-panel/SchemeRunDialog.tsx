import * as Dialog from '@radix-ui/react-dialog'
import { useState } from 'react'
import { X, Play } from 'lucide-react'
import { schemeApi } from '@/services/api/scheme'
import {
  fieldLabel,
  ports,
  initialValues,
  readFields,
  type Fields,
  type GraphScheme,
  type Resource,
} from '@/types/graph'
import { GraphRunView } from './GraphRunView'
import { action, field, primary } from './management-style'

export function InputFields({
  fields,
  values,
  change,
}: {
  fields: Fields
  values: Record<string, string>
  change: (values: Record<string, string>) => void
}) {
  return (
    <div className="space-y-2">
      {Object.entries(fields).map(([key, f]) => {
        const props = {
          className: field,
          value: values[key] ?? '',
          onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) =>
            change({ ...values, [key]: e.target.value }),
        }
        return (
          <label key={key} className="block space-y-1">
            <span>
              {key} · {fieldLabel(f)} {f.description}
            </span>
            {f.type === 'boolean' ? (
              <select {...props}>
                <option value="">请选择</option>
                <option>true</option>
                <option>false</option>
                {f.nullable && <option>null</option>}
              </select>
            ) : f.type === 'object' || f.type === 'array' ? (
              <textarea {...props} placeholder="JSON" />
            ) : (
              <input {...props} placeholder={f.semantic || f.type} />
            )}
          </label>
        )
      })}
    </div>
  )
}

export function SchemeRunDialog({
  scheme,
  resources,
  debug,
  close,
}: {
  scheme: GraphScheme
  resources: Resource[]
  debug: boolean
  close: () => void
}) {
  const fields =
    ports(
      scheme.nodes.find((n) => n.kind === 'start'),
      resources,
    ).exits.out?.fields ?? {}
  const tools = [
    ...new Set(
      scheme.nodes.flatMap((n) =>
        n.kind === 'tool' ? [n.tool_id] : (ports(n, resources).required_tools ?? []),
      ),
    ),
  ]
  const [values, setValues] = useState(() => initialValues(fields))
  const [raw, setRaw] = useState<string | null>(null)
  const [mocks, setMocks] = useState<Record<string, string>>({})
  const [id, setId] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function submit() {
    setError('')
    setBusy(true)
    try {
      const payload = raw === null ? readFields(fields, values) : JSON.parse(raw)
      const mock = Object.fromEntries(
        Object.entries(mocks)
          .filter(([, v]) => v.trim())
          .map(([k, v]) => [k, JSON.parse(v)]),
      )
      const ack = debug
        ? await schemeApi.debug(scheme, payload, mock)
        : await schemeApi.start(scheme.scheme_id, payload)
      if (!ack.accepted)
        throw new Error(ack.code === 'RUN_BUSY' ? 'RUN_BUSY · 工作台已有运行中的方案' : ack.code)
      setId(ack.run_id)
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open) close()
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 bg-black/35 z-50" />
        <Dialog.Content className="fixed z-50 top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 w-[min(94vw,720px)] max-h-[88vh] overflow-y-auto rounded-xl border border-maia-border bg-maia-surface p-5 space-y-4 shadow-xl text-xs text-maia-text">
          <div className="flex items-center justify-between">
            <Dialog.Title className="text-sm font-semibold">
              {debug ? '草稿调试' : '正式运行'} · {scheme.name || scheme.scheme_id}
            </Dialog.Title>
            <Dialog.Close className={action} aria-label="关闭">
              <X size={15} />
            </Dialog.Close>
          </div>
          <Dialog.Description className="text-maia-text-muted">
            {id
              ? '关闭后可在任务监控查看进度。'
              : debug
                ? '执行当前草稿。未配置模拟结果的工具会真实执行。'
                : '执行已保存且启用的方案。'}
          </Dialog.Description>
          {id ? (
            <GraphRunView runId={id} />
          ) : (
            <>
              <div className="flex justify-between items-center">
                <strong>开始节点 · 输入</strong>
                <button
                  className={action}
                  onClick={() => {
                    try {
                      if (raw === null) {
                        const data = Object.fromEntries(
                          Object.entries(values).map(([k, v]) => [
                            k,
                            fields[k]?.type === 'string' ? v : JSON.parse(v || 'null'),
                          ]),
                        )
                        setRaw(JSON.stringify(data, null, 2))
                      } else {
                        setValues(initialValues(fields, JSON.parse(raw)))
                        setRaw(null)
                      }
                      setError('')
                    } catch (e) {
                      setError(String(e))
                    }
                  }}
                >
                  {raw === null ? '切换为 JSON' : '切换为表单'}
                </button>
              </div>
              {raw !== null ? (
                <textarea
                  className={field + ' font-mono'}
                  rows={6}
                  value={raw}
                  onChange={(e) => setRaw(e.target.value)}
                />
              ) : (
                <InputFields fields={fields} values={values} change={setValues} />
              )}
              {debug && tools.length > 0 && (
                <div className="space-y-2">
                  <strong>模拟工具 · 固定返回或逐次返回的 JSON 数组</strong>
                  {tools.map((tid) => {
                    const spec = resources.find((r) => r.kind === 'tool' && r.id === tid)?.contract
                    const key = spec?.protocol_mode === 'ports' ? 'port_outputs' : 'data'
                    return (
                      <label key={tid} className="block space-y-1">
                        {tid}
                        <textarea
                          className={field + ' font-mono'}
                          value={mocks[tid] ?? ''}
                          placeholder={JSON.stringify({
                            status: 'success',
                            [key]: key === 'data' ? {} : { [Object.keys(spec?.exits ?? {})[0] ?? 'out']: {} },
                          })}
                          onChange={(e) => setMocks({ ...mocks, [tid]: e.target.value })}
                        />
                      </label>
                    )
                  })}
                </div>
              )}
              {error && (
                <p role="alert" className="text-maia-danger whitespace-pre-wrap">
                  {error}
                </p>
              )}
              <button className={primary} disabled={busy} onClick={submit}>
                <Play size={13} />
                {busy ? '提交中…' : '开始执行'}
              </button>
            </>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
