import type { ReactNode } from 'react'
import { PreviewFileSidebar } from './PreviewFileSidebar'

/**
 * 预览内容 + 右侧同目录文件列表的统一外壳。
 *
 * 为什么要封装：右侧列表用绝对定位撑满（这样高度只由左侧内容决定，
 * 不会被列表自身的内容反向撑高）。绝对定位要求父级必须是 `relative`、
 * 且左侧要留出列表宽度。这个约束没法用类型表达，调用方很容易漏掉一层
 * `relative`，列表就会定位到页面级的定位祖先上飞走。
 * 把它收进一个组件后，调用方只关心内容和数据。
 *
 * 只有 1 个文件时不渲染列表、也不留出宽度，避免左侧凭空少一块。
 */

/** 列表宽度 + 间距（与 PreviewFileSidebar 的 w-[150px] 对应） */
const SIDEBAR_GUTTER = 'pr-[162px]'

interface PreviewWithSidebarProps {
  /** 与预览区同类的文件（当前目录内） */
  files: Array<Record<string, unknown>>
  /** 当前预览的文件（数据集内相对路径） */
  activePath: string
  onSelect: (path: string) => void
  /**
   * true（默认）：列表高度跟随左侧内容，左侧多高就多高。适合图片/文本/Markdown。
   * false：列表按自身内容长、上限视口，不跟表格一起被拉到几千像素。
   */
  stretch?: boolean
  /**
   * 内容极短时的高度下限（px），保证右侧列表有足够的可见项。
   * 文本预览传大一些（320），图片用默认值即可 —— 图片一行本身就有 200px 左右。
   */
  minHeight?: number
  children: ReactNode
}

export function PreviewWithSidebar({
  files,
  activePath,
  onSelect,
  stretch = true,
  minHeight = 200,
  children,
}: PreviewWithSidebarProps) {
  if (files.length <= 1) {
    return <div className="min-w-0">{children}</div>
  }

  if (!stretch) {
    return (
      <div className="flex gap-3 items-start">
        <div className="flex-1 min-w-0">{children}</div>
        <PreviewFileSidebar
          embedded
          stretch={false}
          files={files}
          activePath={activePath}
          onSelect={onSelect}
        />
      </div>
    )
  }

  return (
    // minHeight 兜底：内容只有一两行时列表也要有足够可见项
    <div className="relative" style={{ minHeight }}>
      <div className={`${SIDEBAR_GUTTER} min-w-0`}>{children}</div>
      <PreviewFileSidebar embedded files={files} activePath={activePath} onSelect={onSelect} />
    </div>
  )
}
