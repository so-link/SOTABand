import { useState, useEffect } from 'react'
import { Loader2, FileText, ChevronLeft, ChevronRight } from 'lucide-react'
import { Card, CardBody } from '@/components/ui/card'
import { datasetFileUrl } from '@/types/workspace'
import { filePathOf } from '@/lib/preview-file-tree'
import { PreviewWithSidebar } from './PreviewWithSidebar'

/** JSON / TXT 等纯文本预览（竖线样式与 MD 文档卡片一致） */
const TEXT_LIMIT = 200_000

interface TextPreviewProps {
  datasetId: string
  /** 当前目录下的文本文件（由中栏按目录过滤后传入） */
  textFiles: Array<Record<string, unknown>>
  /** 当前预览的文件在 textFiles 中的下标（受控，由右侧文件列表驱动） */
  activeIndex?: number
  onActiveChange?: (idx: number) => void
}

export function TextPreview({ datasetId, textFiles, activeIndex = 0, onActiveChange }: TextPreviewProps) {
  const [text, setText] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const index = Math.min(Math.max(0, activeIndex), Math.max(0, textFiles.length - 1))
  const currentFile = textFiles[index]
  // 以相对路径作为加载依赖：textFiles 是每次渲染新创建的数组（filter 产物），
  // 放进依赖会导致无限重取
  const currentPath = currentFile ? filePathOf(currentFile) : ''
  const currentName = (currentFile?.name as string) || currentPath
  const hasPrev = index > 0
  const hasNext = index < textFiles.length - 1

  useEffect(() => {
    if (!currentPath) return
    let cancelled = false
    setLoading(true)
    setText(null)
    fetch(datasetFileUrl(datasetId, currentPath))
      .then((r) => r.text())
      .then((t) => {
        if (cancelled) return
        // JSON 尝试美化缩进，失败按原样展示
        let out = t
        if (currentName.toLowerCase().endsWith('.json')) {
          try { out = JSON.stringify(JSON.parse(t), null, 2) } catch { /* 原样 */ }
        }
        setText(out.length > TEXT_LIMIT ? out.slice(0, TEXT_LIMIT) + '\n…（内容过长，已截断）' : out)
        setLoading(false)
      })
      .catch(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [datasetId, currentPath, currentName])

  if (textFiles.length === 0) return null

  return (
    <Card className="border-maia-border">
      <CardBody>
        {/* 与图片预览同构：左侧内容、右侧同目录文件列表，列表在卡片内部，
            items-stretch 让列表高度跟随卡片而不是自成一张卡 */}
        <PreviewWithSidebar
          // 文本常常只有一两行，列表要留出约 10 项的可见高度，否则被压成一条
          minHeight={320}
          files={textFiles}
          activePath={currentPath}
          onSelect={(p) => {
            const i = textFiles.findIndex((f) => filePathOf(f) === p)
            if (i >= 0) onActiveChange?.(i)
          }}
        >
          <div className="flex flex-col">
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-1.5 min-w-0">
                <FileText className="h-3.5 w-3.5 text-maia-accent shrink-0" />
                <span className="text-[13px] font-medium text-maia-text-secondary truncate">
                  {currentName}
                </span>
                <span className="text-[12px] text-maia-text-muted shrink-0">({index + 1}/{textFiles.length})</span>
              </div>
              {textFiles.length > 1 && (
                <div className="flex items-center gap-1.5 shrink-0">
                  <button
                    onClick={() => hasPrev && onActiveChange?.(index - 1)}
                    disabled={!hasPrev}
                    className="flex items-center gap-1 px-2 h-6 rounded border border-maia-border hover:bg-maia-bg disabled:opacity-30 disabled:cursor-not-allowed text-[12px] text-maia-text-secondary"
                    title="上一篇"
                  >
                    <ChevronLeft className="h-3 w-3" />上一篇
                  </button>
                  <button
                    onClick={() => hasNext && onActiveChange?.(index + 1)}
                    disabled={!hasNext}
                    className="flex items-center gap-1 px-2 h-6 rounded border border-maia-border hover:bg-maia-bg disabled:opacity-30 disabled:cursor-not-allowed text-[12px] text-maia-text-secondary"
                    title="下一篇"
                  >
                    下一篇<ChevronRight className="h-3 w-3" />
                  </button>
                </div>
              )}
            </div>
            {loading ? (
              <div className="flex items-center justify-center py-8">
                <Loader2 className="h-5 w-5 animate-spin text-maia-text-muted" />
              </div>
            ) : text === null ? (
              <div className="text-[12px] text-maia-text-muted py-4 text-center">无法加载文件</div>
            ) : text.trim() === '' ? (
              // 空文件（含只有空白字符）渲染空 <pre> 会让人以为是加载失败
              <div className="flex items-center justify-center py-8 text-[12px] text-maia-text-muted">
                文件内容为空
              </div>
            ) : (
              <pre className="text-[13px] font-mono leading-[22px] text-maia-text whitespace-pre-wrap break-all bg-maia-bg rounded p-3 border border-maia-border max-h-[420px] overflow-auto">
                {text}
              </pre>
            )}
          </div>
        </PreviewWithSidebar>
      </CardBody>
    </Card>
  )
}
