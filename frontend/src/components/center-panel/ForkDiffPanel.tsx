/**
 * 上游差异面板（V5 fork 派生线）——工具详情与 Agent 详情共用。
 *
 * 三方对比的归因与可执行动作集中在这里，避免两份页面各写一套导致行为漂移：
 * - upstream / upstream_added：只加不改，直接「同步上游」；
 * - both：双方都改，只能「强制覆盖」，且必须二次确认（本地改动会丢失，
 *   同步前后端会自动快照 pre-sync，可在「历史版本」回滚）；
 * - unknown：缺少该文件的基准，无法判断归因，展示 current_diff 并走同样的
 *   强制覆盖确认；整体缺基准时提供非破坏性的「重建对比基准」。
 *
 * 旧的 inline 实现把 unknown 只接到「同步上游」（必然 no_base 冲突）且不渲染
 * 任何 diff，形成死路——改动前请保留上面这组语义。
 */
import { Loader2, X } from 'lucide-react'
import { confirmDialog } from '@/components/ui/confirm-dialog'

const LABELS: Record<string, string> = {
  upstream: '上游已改',
  local: '本地已改',
  both: '双方都改',
  same: '内容一致',
  unknown: '无法判断',
  local_added: '本地新增',
  upstream_added: '上游新增',
}

function statusClass(status: string): string {
  if (status === 'both') return 'text-maia-danger'
  if (status === 'upstream' || status === 'upstream_added') return 'text-maia-warning'
  return 'text-maia-text-muted'
}

export function ForkDiffPanel({
  testId, baseAvailable, files, busy, syncMsg, rebuildBusy = false,
  onClose, onSync, onRebuildBase, onRefork,
}: {
  testId: string
  baseAvailable: boolean
  files: Array<Record<string, unknown>>
  busy: boolean
  syncMsg: string
  /** 重建基准 / 重新复制共用的提交态 */
  rebuildBusy?: boolean
  onClose: () => void
  onSync: (path: string, force: boolean) => void | Promise<void>
  onRebuildBase?: () => void | Promise<void>
  onRefork?: () => void | Promise<void>
}) {
  const forceOverwrite = async (path: string) => {
    const ok = await confirmDialog({
      title: '用上游内容强制覆盖？',
      description: `${path} 本地也改过，覆盖后本地内容会丢失。同步前会自动保存一份历史版本（pre-sync），可在「历史版本」里回滚。`,
      confirmText: '强制覆盖',
      danger: true,
    })
    if (!ok) return
    await onSync(path, true)
  }

  return (
    <div data-testid={testId} className="px-3 py-2 border-t border-maia-border/60 max-h-64 overflow-auto">
      <div className="flex items-center justify-between mb-1">
        <span className="text-[12px] font-medium text-maia-text-secondary">
          上游差异（fork 基准 → 当前上游 / 当前本地）
        </span>
        <button onClick={onClose}>
          <X className="h-3 w-3 text-maia-text-muted" />
        </button>
      </div>

      {!baseAvailable && (
        <div className="mb-1 space-y-1">
          <p className="text-[12px] text-maia-warning">
            该副本缺少对比基准，无法判断每个文件是谁改的。可先重建基准（不覆盖本地文件），
            或直接用最新上游重新复制副本（会丢失本地修改）。
          </p>
          <div className="flex items-center gap-3">
            {onRebuildBase && (
              <button
                data-testid={`${testId}-rebuild-base`}
                disabled={rebuildBusy}
                title="把当前上游内容存为新的对比基准，不修改本地副本文件"
                className="inline-flex items-center gap-1 text-[12px] text-maia-accent hover:underline disabled:opacity-40"
                onClick={() => void onRebuildBase()}
              >
                {rebuildBusy ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
                重建对比基准
              </button>
            )}
            {onRefork && (
              <button
                disabled={rebuildBusy}
                title="用最新上游整份覆盖我的副本（本地修改会丢失）"
                className="text-[12px] text-maia-warning hover:underline disabled:opacity-40"
                onClick={() => void onRefork()}
              >
                用最新上游重新复制
              </button>
            )}
          </div>
        </div>
      )}

      {files.filter((f) => String(f.status) !== 'unchanged').map((f) => {
        const status = String(f.status)
        const path = String(f.path)
        const canSync = status === 'upstream' || status === 'upstream_added'
        const needsForce = status === 'both' || status === 'unknown'
        return (
          <div key={path} className="py-1 border-t border-maia-border-light">
            <div className="flex items-center gap-2 text-[12px]">
              <span className="font-mono text-maia-text-muted truncate">{path}</span>
              <span className={statusClass(status)}>{LABELS[status] || status}</span>
              {canSync && (
                <button className="ml-auto text-maia-accent hover:underline disabled:opacity-40"
                  disabled={busy}
                  onClick={() => void onSync(path, false)}>同步上游</button>
              )}
              {needsForce && (
                <button className="ml-auto text-maia-warning hover:underline disabled:opacity-40"
                  disabled={busy}
                  title="本地内容会被上游覆盖，确认后可在「历史版本」回滚"
                  onClick={() => void forceOverwrite(path)}>强制覆盖</button>
              )}
            </div>

            {status === 'unknown' && (
              <p className="mt-0.5 text-[11px] text-maia-text-muted">
                缺少该文件的基准，无法判断归因；下方是「本地 → 上游」的当前差异。
              </p>
            )}
            {typeof f.upstream_diff === 'string' && f.upstream_diff && (
              <>
                <div className="mt-1 text-[11px] text-maia-text-muted">上游改动</div>
                <pre className="mt-0.5 max-h-32 overflow-auto rounded bg-maia-code-bg p-2 text-[12px] font-mono text-maia-code-text whitespace-pre">
                  {f.upstream_diff}
                </pre>
              </>
            )}
            {typeof f.local_diff === 'string' && f.local_diff && (
              <>
                <div className="mt-1 text-[11px] text-maia-warning">本地改动（强制覆盖后会丢失）</div>
                <pre className="mt-0.5 max-h-32 overflow-auto rounded bg-maia-code-bg p-2 text-[12px] font-mono text-maia-code-text whitespace-pre">
                  {f.local_diff}
                </pre>
              </>
            )}
            {typeof f.current_diff === 'string' && f.current_diff && (
              <pre className="mt-1 max-h-32 overflow-auto rounded bg-maia-code-bg p-2 text-[12px] font-mono text-maia-code-text whitespace-pre">
                {f.current_diff}
              </pre>
            )}
          </div>
        )
      })}
      {syncMsg && <p className="mt-1 text-[12px] text-maia-text-muted">{syncMsg}</p>}
    </div>
  )
}
