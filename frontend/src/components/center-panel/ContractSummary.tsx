import { fieldLabel, type ResourceContract } from '@/types/graph'

export function ContractSummary({ contract, error }: { contract: ResourceContract | null; error?: string }) {
  if (error) return <p className="text-xs text-maia-danger p-2">{error}</p>
  if (!contract) return null
  return (
    <details className="text-xs max-h-36 overflow-auto px-4 py-2 border-b border-maia-border text-maia-text-secondary">
      <summary className="cursor-pointer text-maia-accent">
        V2 契约 · {Object.keys(contract.entries).length} 个入口 · {Object.keys(contract.exits).length} 个出口
        · 依赖工具 {contract.required_tools?.join('、') || '无'}
      </summary>
      {[contract.entries, contract.exits].map((ports, i) =>
        Object.entries(ports).map(([name, port]) => (
          <p key={i + name} className="py-1 break-all">
            {i ? '出口' : '入口'} {name} ·{' '}
            {Object.entries(port.fields ?? {})
              .map(([k, v]) => k + ' ' + fieldLabel(v))
              .join('，') || '无字段'}
          </p>
        )),
      )}
    </details>
  )
}
