import { useEffect, useRef } from 'react'
import { fileNameOf, filePathOf } from '@/lib/preview-file-tree'

interface PreviewFileSidebarProps {
  /** 当前目录下与预览区同类的文件 */
  files: Array<Record<string, unknown>>
  /** 当前正在预览的文件（数据集内相对路径） */
  activePath: string
  onSelect: (path: string) => void
  /**
   * 嵌在预览卡片内部时用 true：
   * 去掉自带外框与圆角，改由父级的卡片提供边框；高度跟随父级（父级 items-stretch），
   * 与图片预览的列表保持一致，避免文本预览的列表看起来是"另一个卡片"。
   * 独立使用时（false）保留外框与固定最大高度。
   */
  embedded?: boolean
  /**
   * 高度策略：
   * - true（默认）：跟随左侧内容（父级 items-stretch），左侧多高就多高。
   *   图片/文本/Markdown 用这个 —— 图片 2 行时列表就 2 行高，不会反过来把卡片撑大。
   * - false：按自身内容高度、最多到视口，适合高度不可控的表格（几十行表格
   *   会把列表拉到几千像素）。
   */
  stretch?: boolean
}

/**
 * 预览区右侧的同目录文件列表。
 *
 * 为什么需要：一个目录里可能有几百个 txt / 图片，只靠「上一篇/下一篇」翻页
 * 无法定位到具体哪个文件。这里把同目录同类文件平铺出来，点哪个看哪个，
 * 当前项高亮并自动滚到可视区域。
 *
 * 只列**当前目录**的文件：跨目录的文件由右栏的目录树负责导航，两处职责不重叠。
 */
export function PreviewFileSidebar({
  files,
  activePath,
  onSelect,
  embedded = false,
  stretch = true,
}: PreviewFileSidebarProps) {
  const listRef = useRef<HTMLDivElement>(null)

  // 选中项变化时把它滚进可视区（nearest：不打断用户当前的滚动位置）
  useEffect(() => {
    const el = listRef.current?.querySelector('[data-active="true"]') as HTMLElement | null
    el?.scrollIntoView({ block: 'nearest' })
  }, [activePath])

  if (files.length <= 1) return null

  return (
    <div
      className={
        embedded
          ? stretch
            // 绝对定位撑满父级（父级 relative、左侧内容留 pr-[162px]）。
            // 关键：不能靠 flex 的 items-stretch —— 那样容器高度会被右侧 200 项的
            // 内容撑开，左侧图片只有 2 行也会被拉出一大片空白。
            // 绝对定位时高度只由父级（左侧内容）决定，列表在内部滚动。
            ? 'absolute top-0 right-0 bottom-0 w-[150px] flex flex-col border-l border-maia-border'
            // 表格区高度不可控，按自身内容长、上限视口
            : 'w-[150px] shrink-0 flex flex-col self-start h-fit min-h-[160px] max-h-[calc(100vh-220px)] border-l border-maia-border'
          : 'w-[156px] shrink-0 flex flex-col rounded border border-maia-border bg-maia-surface overflow-hidden'
      }
    >
      <div className="h-8 px-2 flex items-center shrink-0 border-b border-maia-border text-[12px] text-maia-text-muted">
        本目录 {files.length} 个
      </div>
      <div
        ref={listRef}
        // flex-1 + min-h-0：stretch 模式下填满父级高度并在内部滚动；
        // h-fit 模式下按内容撑开、超出 max-h 才滚动。
        className={`flex-1 min-h-0 overflow-y-auto p-1 ${embedded ? '' : 'max-h-[420px]'}`}
      >
        {files.map((f) => {
          const path = filePathOf(f)
          const active = path === activePath
          return (
            <button
              key={path}
              data-active={active ? 'true' : 'false'}
              onClick={() => onSelect(path)}
              title={path}
              className={`w-full text-left rounded px-1.5 py-1 truncate text-[12px] transition-colors ${
                active
                  ? 'bg-maia-accent-light text-maia-accent'
                  : 'text-maia-text-secondary hover:bg-maia-bg hover:text-maia-text'
              }`}
            >
              {fileNameOf(f)}
            </button>
          )
        })}
      </div>
    </div>
  )
}
