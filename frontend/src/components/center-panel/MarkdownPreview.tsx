import { useState, useEffect } from 'react'
import { Loader2, FileText, ChevronLeft, ChevronRight } from 'lucide-react'
import { Card, CardBody } from '@/components/ui/card'
import { datasetFileUrl } from '@/types/workspace'
import { filePathOf } from '@/lib/preview-file-tree'
import { PreviewWithSidebar } from './PreviewWithSidebar'

/** 轻量 Markdown → HTML 渲染器（零依赖） */
function renderMarkdown(md: string): string {
  // 转义 HTML
  let html = md
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')

  // 代码块 ```...```
  html = html.replace(/```(\w*)\n([\s\S]*?)```/g, (_, _lang, code) =>
    `<pre class="bg-maia-bg border border-maia-border rounded p-3 my-2 overflow-auto text-[13px] leading-[22px]"><code>${code.trim()}</code></pre>`
  )

  // 行内代码 `...`
  html = html.replace(/`([^`]+)`/g, '<code class="bg-maia-bg text-maia-accent px-1 py-0.5 rounded text-[12px]">$1</code>')

  // 标题
  html = html.replace(/^#### (.+)$/gm, '<h4 class="text-sm font-semibold text-maia-text-heading mt-4 mb-1">$1</h4>')
  html = html.replace(/^### (.+)$/gm, '<h3 class="text-base font-semibold text-maia-text-heading mt-4 mb-1">$1</h3>')
  html = html.replace(/^## (.+)$/gm, '<h2 class="text-lg font-semibold text-maia-text-heading mt-5 mb-2 pb-1 border-b border-maia-border">$1</h2>')
  html = html.replace(/^# (.+)$/gm, '<h1 class="text-xl font-bold text-maia-text-heading mt-5 mb-3 pb-1 border-b border-maia-border">$1</h1>')

  // 粗体 **...** 和斜体 *...*
  html = html.replace(/\*\*(.+?)\*\*/g, '<strong class="font-semibold text-maia-text">$1</strong>')
  html = html.replace(/\*(.+?)\*/g, '<em>$1</em>')

  // 水平线
  html = html.replace(/^---$/gm, '<hr class="border-maia-border my-3" />')

  // 无序列表 - item
  html = html.replace(/^[\s]*[-*] (.+)$/gm, '<li class="text-maia-text ml-4 list-disc">$1</li>')
  // 有序列表 1. item
  html = html.replace(/^[\s]*\d+\. (.+)$/gm, '<li class="text-maia-text ml-4 list-decimal">$1</li>')

  // 表格
  html = html.replace(/\|(.+)\|\n\|[-| :]+\|\n((?:\|.+\|\n?)*)/g, (_, header, rows) => {
    const headers = header.split('|').map((h: string) => h.trim()).filter(Boolean)
    const ths = headers.map((h: string) => `<th class="border border-maia-border bg-maia-bg px-2 py-1 text-left text-[12px] font-medium text-maia-text-secondary">${h}</th>`).join('')
    const bodyRows = rows.trim().split('\n').map((row: string) => {
      const cells = row.split('|').map((c: string) => c.trim()).filter(Boolean)
      return `<tr>${cells.map((c: string) => `<td class="border border-maia-border px-2 py-1 text-[12px] text-maia-text">${c}</td>`).join('')}</tr>`
    }).join('')
    return `<table class="border-collapse my-2 w-full text-[12px]"><thead><tr>${ths}</tr></thead><tbody>${bodyRows}</tbody></table>`
  })

  // 链接 [text](url)
  html = html.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" class="text-maia-accent hover:underline">$1</a>')

  // 图片 ![...](url)
  html = html.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, '<img src="$2" alt="$1" class="max-w-full rounded my-2" />')

  // 引用 >
  html = html.replace(/^> (.+)$/gm, '<blockquote class="border-l-2 border-maia-accent/50 pl-3 my-2 text-maia-text-muted text-[13px]">$1</blockquote>')

  // 段落（连续的非空行合并为 <p>）
  const lines = html.split('\n')
  const result: string[] = []
  let paragraph: string[] = []
  const isBlock = (l: string) => /^<(h[1-4]|pre|table|hr|ul|ol|li|blockquote|img|div)/.test(l.trim())

  for (const line of lines) {
    const trimmed = line.trim()
    if (!trimmed) {
      if (paragraph.length > 0) {
        result.push(`<p class="text-maia-text text-[13px] leading-relaxed my-1">${paragraph.join(' ')}</p>`)
        paragraph = []
      }
      continue
    }
    if (isBlock(trimmed)) {
      if (paragraph.length > 0) {
        result.push(`<p class="text-maia-text text-[13px] leading-relaxed my-1">${paragraph.join(' ')}</p>`)
        paragraph = []
      }
      result.push(trimmed)
    } else {
      paragraph.push(trimmed)
    }
  }
  if (paragraph.length > 0) {
    result.push(`<p class="text-maia-text text-[13px] leading-relaxed my-1">${paragraph.join(' ')}</p>`)
  }

  return result.join('\n')
}

interface MarkdownPreviewProps {
  datasetId: string
  /** 当前目录下的 Markdown 文件（由中栏按目录过滤后传入） */
  mdFiles: Array<Record<string, unknown>>
  /** 当前预览的文件在 mdFiles 中的下标（受控，由右侧文件列表驱动） */
  activeIndex?: number
  onActiveChange?: (idx: number) => void
}

export function MarkdownPreview({ datasetId, mdFiles, activeIndex = 0, onActiveChange }: MarkdownPreviewProps) {
  const [html, setHtml] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const index = Math.min(Math.max(0, activeIndex), Math.max(0, mdFiles.length - 1))
  const currentFile = mdFiles[index]
  // 以相对路径作为加载依赖：mdFiles 是每次渲染新创建的数组（filter 产物），
  // 放进依赖会导致无限重取
  const currentPath = currentFile ? filePathOf(currentFile) : ''
  const currentName = (currentFile?.name as string) || currentPath
  const hasPrev = index > 0
  const hasNext = index < mdFiles.length - 1

  useEffect(() => {
    if (!currentPath) return
    let cancelled = false
    setLoading(true)
    setHtml(null)
    fetch(datasetFileUrl(datasetId, currentPath))
      .then((r) => r.text())
      .then((text) => {
        if (!cancelled) {
          setHtml(renderMarkdown(text))
          setLoading(false)
        }
      })
      .catch(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [datasetId, currentPath])

  if (mdFiles.length === 0) return null

  return (
    <Card className="border-maia-border">
      <CardBody>
        {/* 与图片预览同构：左侧内容、右侧同目录文件列表，列表在卡片内部 */}
        <PreviewWithSidebar
          files={mdFiles}
          activePath={currentPath}
          onSelect={(p) => {
            const i = mdFiles.findIndex((f) => filePathOf(f) === p)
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
                <span className="text-[12px] text-maia-text-muted shrink-0">({index + 1}/{mdFiles.length})</span>
              </div>
              {mdFiles.length > 1 && (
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
            ) : html === null ? (
              <div className="text-[12px] text-maia-text-muted py-4 text-center">无法加载文件</div>
            ) : html.trim() === '' ? (
              // 空文件曾被当成"加载失败"（html 为 '' 是 falsy）
              <div className="flex items-center justify-center py-8 text-[12px] text-maia-text-muted">
                文件内容为空
              </div>
            ) : (
              <div className="markdown-body" dangerouslySetInnerHTML={{ __html: html }} />
            )}
          </div>
        </PreviewWithSidebar>
      </CardBody>
    </Card>
  )
}
