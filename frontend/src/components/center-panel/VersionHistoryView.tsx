import { History, Loader2, X } from 'lucide-react'

export interface VersionPreview {
  seq: number
  code: string
  diff?: string
}

export function VersionHistoryView({
  versions, preview, busy, loading = false, error = null, canEdit = true,
  testIdPrefix, onPreview, onRollback, onPin, onClose,
}: {
  versions: Array<Record<string, unknown>>
  preview: VersionPreview | null
  busy: boolean
  /** 列表首次加载中：不能与「暂无历史版本」混用，否则会误报空列表 */
  loading?: boolean
  error?: string | null
  /** 是否允许回滚 / 保留：公共层版本仅系统身份可写 */
  canEdit?: boolean
  testIdPrefix: string
  onPreview: (seq: number) => void
  onRollback: (seq: number) => void
  onPin?: (seq: number, pinned: boolean) => void
  onClose: () => void
}) {
  return (
    <div data-testid={`${testIdPrefix}-versions-panel`}
      className="h-full flex flex-col rounded-lg border border-maia-border bg-maia-bg/40 overflow-hidden">
      <div className="flex items-center gap-2 px-3 h-10 border-b border-maia-border shrink-0">
        <History className="h-4 w-4 text-maia-accent" />
        <span className="text-[13px] font-medium text-maia-text-secondary">历史版本</span>
        <span className="text-[12px] text-maia-text-muted">
          {loading ? '加载中…' : `${versions.length} 个版本`}
        </span>
        {busy && <Loader2 className="h-3 w-3 animate-spin text-maia-accent" />}
        {!canEdit && (
          <span className="text-[11px] text-maia-text-muted truncate">公共版本仅系统身份可回滚 / 保留</span>
        )}
        <button className="ml-auto text-maia-text-muted hover:text-maia-text" onClick={onClose} title="关闭">
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="flex-1 min-h-0 flex">
        <div className="w-72 shrink-0 border-r border-maia-border overflow-auto">
          {error && (
            <p className="px-3 py-2 text-[12px] text-maia-danger whitespace-pre-wrap break-words border-b border-maia-border-light">
              出错：{error}
            </p>
          )}
          {!error && loading && versions.length === 0 && (
            <p className="px-3 py-3 text-[12px] text-maia-text-muted">正在加载历史版本…</p>
          )}
          {!error && !loading && versions.length === 0 && (
            <p className="px-3 py-3 text-[12px] text-maia-text-muted">暂无历史版本（仅在你保存修改后生成）</p>
          )}
          {versions.slice().reverse().map((v) => {
            const seq = Number(v.seq)
            const active = preview?.seq === seq
            return (
              <div key={seq}
                className={`px-3 py-2 border-b border-maia-border-light text-[12px] ${active ? 'bg-maia-accent/10' : 'hover:bg-maia-sidebar-hover'}`}>
                <div className="flex items-center gap-2">
                  <span className="font-mono text-maia-text">v{String(seq).padStart(6, '0')}</span>
                  {String(v.line || '') === 'system' && (
                    <span className="text-[10px] px-1 rounded border border-maia-border text-maia-text-muted">上游</span>
                  )}
                  {v.pinned ? <span className="text-[10px] text-maia-success">保留</span> : null}
                  <span className="ml-auto text-[11px] text-maia-text-muted">{String(v.source || '')}</span>
                </div>
                <div className="mt-0.5 text-[11px] text-maia-text-muted truncate">{String(v.created_at || '')}</div>
                <div className="mt-1 flex items-center gap-3">
                  <button className="text-maia-accent hover:underline" onClick={() => onPreview(seq)}>查看</button>
                  {canEdit && (
                    <button className="text-maia-warning hover:underline" onClick={() => onRollback(seq)}>回滚</button>
                  )}
                  {canEdit && onPin && (
                    <button
                      data-testid={`${testIdPrefix}-version-pin-${seq}`}
                      disabled={busy}
                      title={v.pinned
                        ? '取消保留：该版本会重新参与「保留最近 20 个」的清理'
                        : '保留该版本：不会被「保留最近 20 个」的清理删除'}
                      className="text-maia-text-muted hover:text-maia-success hover:underline disabled:opacity-40"
                      onClick={() => onPin(seq, !v.pinned)}
                    >
                      {v.pinned ? '取消保留' : '保留'}
                    </button>
                  )}
                </div>
              </div>
            )
          })}
        </div>

        <div className="flex-1 min-w-0 overflow-auto p-3">
          {preview ? (
            <>
              <div className="mb-2 text-[12px] text-maia-text-muted">
                {preview.diff
                  ? `与当前代码的差异（current → v${String(preview.seq).padStart(6, '0')}）`
                  : `版本 v${String(preview.seq).padStart(6, '0')} 代码`}
              </div>
              <pre data-testid={`${testIdPrefix}-version-preview`}
                className="min-h-[240px] overflow-auto rounded bg-maia-code-bg p-3 text-[12px] font-mono leading-[20px] text-maia-code-text whitespace-pre">
                {preview.diff || preview.code}
              </pre>
            </>
          ) : (
            <p className="text-[12px] text-maia-text-muted">选择左侧版本查看代码或差异</p>
          )}
        </div>
      </div>
    </div>
  )
}
