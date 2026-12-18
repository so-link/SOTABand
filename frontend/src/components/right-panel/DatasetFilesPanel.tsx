import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { ChevronDown, ChevronRight, Download, File, Folder, FolderOpen, Loader2, Trash2 } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { confirmDialog, alertDialog } from '@/components/ui/confirm-dialog'
import { useResourceStore } from '@/stores/resource-store'
import { datasetFileUrl } from '@/types/workspace'
import { authedUrl } from '@/services/api/auth'
import { dataApi } from '@/services/api/data'
import { MediaPreviewModal } from '@/components/ui/media-preview-modal'
import {
  buildPreviewTree,
  dirOfPath,
  fileSizeOf,
  formatBytes,
  type PreviewTreeNode,
} from '@/lib/preview-file-tree'

/**
 * 数据集预览的文件列表（右栏）。
 * 文件清单由中栏 DataPreviewView 拉取后写入 store，这里只负责展示与点选：
 * 点 CSV / Markdown / 文本切换中栏对应预览；图片/视频/PDF 等其他类型用页内模态框
 * 放大查看（不再 window.open 新开浏览器标签）。
 *
 * 2026-12：由平铺列表改为目录树。后端返回的 `path` 本来就含子目录，
 * 平铺展示会让 train/ 与 val/ 下的同名文件看起来完全一样。
 * 树节点持有原文件对象引用（见 lib/preview-file-tree.ts 的说明），
 * 选中态仍按 `tableFiles.indexOf(f)` 判定，不可改为复制对象。
 */
export function DatasetFilesPanel({ hideHeader = false }: { hideHeader?: boolean }) {
  const previewDatasetId = useResourceStore((s) => s.previewDatasetId)
  const dataResources = useResourceStore((s) => s.dataResources)
  const cachedDataset = useResourceStore((s) => s.cachedDatasetForDetail)
  const previewFiles = useResourceStore((s) => s.previewFiles)
  // 选中态用相对路径表达：中栏按目录过滤后，全量下标与目录内子集下标含义不同，
  // 用下标会让「右栏选中的」和「中栏显示的」指向不同文件
  const previewDir = useResourceStore((s) => s.previewDir)
  const setPreviewDir = useResourceStore((s) => s.setPreviewDir)
  const activeImagePath = useResourceStore((s) => s.activeImagePath)
  const activeCsvPath = useResourceStore((s) => s.activeCsvPath)
  const activeMdPath = useResourceStore((s) => s.activeMdPath)
  const activeTextPath = useResourceStore((s) => s.activeTextPath)
  const setActivePath = useResourceStore((s) => s.setActivePath)
  const previewEditable = useResourceStore((s) => s.previewEditable)
  const requestPreviewRefresh = useResourceStore((s) => s.requestPreviewRefresh)
  const [removingPath, setRemovingPath] = useState<string | null>(null)

  /** 删除数据集内对象：二次确认 → 调用接口 → 通知中栏重新拉取预览 */
  const handleRemove = async (path: string, name: string, isDir: boolean) => {
    if (!previewDatasetId || !path || removingPath) return
    const ok = await confirmDialog({
      title: isDir ? `删除目录「${name}」？` : `删除文件「${name}」？`,
      description: '将从数据集目录中物理删除该对象，不可恢复。',
      confirmText: '删除',
      danger: true,
    })
    if (!ok) return
    setRemovingPath(path)
    try {
      await dataApi.removeFiles(previewDatasetId, [path])
      requestPreviewRefresh()
    } catch (e) {
      // 后端在部分对象删除失败时仍会同步磁盘/元数据，刷新预览避免停留在旧清单
      requestPreviewRefresh()
      await alertDialog('删除失败', e instanceof Error ? e.message : String(e))
    } finally {
      setRemovingPath(null)
    }
  }

  const isFmt = (f: Record<string, unknown>, exts: string[]) => exts.includes(((f.format as string) || '').toLowerCase())
  const tableFiles = previewFiles.filter((f) => isFmt(f, ['csv', 'tsv', 'xlsx', 'xls', 'parquet', 'pq']))
  const mdFiles = previewFiles.filter((f) => isFmt(f, ['md']))
  const textFiles = previewFiles.filter((f) => isFmt(f, ['json', 'jsonl', 'txt']))
  const inlineFmt = (f: Record<string, unknown>) =>
    tableFiles.includes(f) || mdFiles.includes(f) || textFiles.includes(f)
  // 中栏不做内嵌预览的文件（图片/视频/PDF/其他）统一交给模态框，保持可连续翻页
  const modalFiles = previewFiles.filter((f) => !inlineFmt(f))
  // 正在模态框查看的文件在 modalFiles 中的下标，-1 表示未打开
  const [modalIndex, setModalIndex] = useState(-1)
  // 目录树：collapsed 为空 = 全部展开，点目录行切换
  const tree = useMemo(() => buildPreviewTree(previewFiles), [previewFiles])
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  // 文件多时默认折叠：YOLO 这类数据集动辄上千文件，全展开会让右栏一次渲染上千行。
  // 阈值取 200，普通数据集（几十个文件）仍然默认展开，打开就能看到结构。
  useEffect(() => {
    if (previewFiles.length <= 200) {
      setCollapsed(new Set())
      return
    }
    const dirs = new Set<string>()
    const walk = (n: PreviewTreeNode) => {
      if (n.type === 'dir' && n.path) dirs.add(n.path)
      n.children.forEach(walk)
    }
    walk(tree)
    setCollapsed(dirs)
  }, [previewFiles.length, tree])
  const toggleDir = (path: string) => setCollapsed((prev) => {
    const next = new Set(prev)
    if (next.has(path)) next.delete(path)
    else next.add(path)
    return next
  })
  // 所有可折叠的目录路径，供「全部展开 / 全部收起」使用。
  // e2e 断言「右栏文件行数 == preview.files 长度」前需要先展开，否则大文件集
  // 默认折叠会让计数对不上。
  const dirPaths = useMemo(() => {
    const out: string[] = []
    const walk = (n: PreviewTreeNode) => {
      if (n.type === 'dir' && n.path) out.push(n.path)
      n.children.forEach(walk)
    }
    walk(tree)
    return out
  }, [tree])
  const allCollapsed = dirPaths.length > 0 && dirPaths.every((p) => collapsed.has(p))
  const toggleAll = () => setCollapsed(allCollapsed ? new Set() : new Set(dirPaths))
  // 数据集名以中栏实际预览的数据集为准（多标签下随激活标签变化）
  const dataset = (previewDatasetId && dataResources.find((r) => r.id === previewDatasetId))
    ?? (cachedDataset?.id === previewDatasetId ? cachedDataset : null)

  const fileUrl = (f: Record<string, unknown>) => {
    if (!previewDatasetId) return ''
    const relPath = (f.path as string) || (f.name as string)
    // 模态框内 <img>/<video> 与下载都是原生请求，带不了 Authorization 头：追加 ?auth_token=
    return relPath ? authedUrl(datasetFileUrl(previewDatasetId, relPath)) : ''
  }

  const download = (url: string, name: string) => {
    // 用隐藏 <a download> 触发下载：window.open 会新开浏览器窗口/标签
    const a = document.createElement('a')
    a.href = url
    a.download = name
    a.click()
  }

  /**
   * 递归渲染目录树。
   *
   * 文件行必须用 `node.file`（store 里的原对象）参与 indexOf 判定，
   * 不能用展开复制出来的新对象 —— 否则 tableFiles.indexOf 恒为 -1，
   * 点文件不会切换中栏预览。树的构建保证了这个引用（见 lib/preview-file-tree.ts）。
   *
   * 缩进用 paddingLeft 而不是嵌套容器：675 个文件时嵌套层级会让右栏可用宽度
   * 被逐层吃掉，扁平渲染 + 固定步进更稳。
   */
  const renderNode = (node: PreviewTreeNode): ReactNode => {
    if (node.type === 'dir') {
      const folded = collapsed.has(node.path)
      // 中栏按这个目录过滤内容，所以当前目录要在树上高亮
      const isCurrent = node.path === previewDir
      return (
        <div key={`dir:${node.path}`}>
          <div
            onClick={() => setPreviewDir(node.path)}
            title={node.path}
            className={`group flex items-center gap-1 rounded py-1 pr-1.5 cursor-pointer transition-colors ${
              isCurrent
                ? 'bg-maia-accent-light text-maia-accent'
                : 'text-maia-text-secondary hover:bg-maia-bg'
            }`}
            style={{ paddingLeft: 2 + Math.max(0, node.depth - 1) * 8 }}
          >
            {/* 折叠箭头独立成按钮：点目录行是「切换中栏目录」，点箭头才是「展开/收起」 */}
            <button
              onClick={(e) => { e.stopPropagation(); toggleDir(node.path) }}
              className="shrink-0 p-0.5 rounded hover:bg-maia-sidebar-hover"
              title={folded ? '展开' : '收起'}
            >
              {folded
                ? <ChevronRight className="h-3 w-3" />
                : <ChevronDown className="h-3 w-3" />}
            </button>
            {folded
              ? <Folder className="h-3 w-3 shrink-0 text-amber-400" />
              : <FolderOpen className="h-3 w-3 shrink-0 text-amber-400" />}
            <span className="min-w-0 flex-1 truncate text-[12px]">{node.name}</span>
            <span className="text-[11px] text-maia-text-muted shrink-0">{node.fileCount}</span>
            {previewEditable && node.path && (
              <button
                data-testid={`data-preview-delete-dir-${node.path}`}
                onClick={(e) => { e.stopPropagation(); handleRemove(node.path, node.name, true) }}
                disabled={removingPath === node.path}
                className="opacity-0 group-hover:opacity-100 p-0.5 rounded hover:text-maia-danger transition-all shrink-0"
                title="从数据集删除该目录"
              >
                {removingPath === node.path
                  ? <Loader2 className="h-3 w-3 animate-spin" />
                  : <Trash2 className="h-3 w-3" />}
              </button>
            )}
          </div>
          {!folded && node.children.map(renderNode)}
        </div>
      )
    }

    const f = node.file
    if (!f) return null
    const name = node.name
    const path = node.path
    const fmt = ((f.format as string) || '').toUpperCase()
    const size = fileSizeOf(f)
    const csvIdx = tableFiles.indexOf(f)
    const mdIdx = mdFiles.indexOf(f)
    const textIdx = textFiles.indexOf(f)
    const isActive = csvIdx >= 0 ? path === activeCsvPath
      : mdIdx >= 0 ? path === activeMdPath
        : textIdx >= 0 ? path === activeTextPath
          : path === activeImagePath
    const url = fileUrl(f)
    const inModal = !inlineFmt(f)
    // 规范文档为该文件登记的说明（例如 ETF 的标的名称）
    const desc = (f.description as string) || ''

    const onClick = () => {
      // 点文件同时把中栏切到它所在目录：中栏按目录过滤，不切的话这个文件不在展示范围里
      setPreviewDir(dirOfPath(path))
      if (csvIdx >= 0) setActivePath('csv', path)
      else if (mdIdx >= 0) setActivePath('md', path)
      else if (textIdx >= 0) setActivePath('text', path)
      else if (inModal) {
        setActivePath('image', path)
        setModalIndex(modalFiles.indexOf(f))
      }
    }

    return (
      <div
        key={`file:${node.path}`}
        data-testid="data-preview-file-row"
        data-file-name={name}
        data-file-path={node.path}
        onClick={onClick}
        // 子目录存在同名文件，悬停给出完整相对路径才能区分
        title={node.path}
        className={`group rounded py-1.5 pr-2 cursor-pointer transition-colors ${
          isActive ? 'bg-maia-accent-light text-maia-accent' : 'text-maia-text hover:bg-maia-bg'
        }`}
        style={{ paddingLeft: 18 + Math.max(0, node.depth - 1) * 8 }}
      >
        <div className="flex items-center gap-2">
          <File className="h-3 w-3 shrink-0 text-maia-text-muted" />
          <span className="min-w-0 flex-1 truncate text-[12px]">{name}</span>
          <Badge variant="default" className="text-[10px] shrink-0">{fmt}</Badge>
          {size > 0 && (
            <span className="text-[11px] text-maia-text-muted shrink-0">{formatBytes(size)}</span>
          )}
          {url && (
            <button
              className="opacity-0 group-hover:opacity-100 p-0.5 rounded hover:text-maia-accent transition-all shrink-0"
              title="下载文件"
              onClick={(e) => { e.stopPropagation(); download(url, name) }}
            >
              <Download className="h-3 w-3" />
            </button>
          )}
          {previewEditable && (
            <button
              data-testid={`data-preview-delete-file-${path}`}
              className="opacity-0 group-hover:opacity-100 p-0.5 rounded hover:text-maia-danger transition-all shrink-0"
              title="从数据集删除该文件"
              disabled={removingPath === path}
              onClick={(e) => { e.stopPropagation(); handleRemove(path, name, false) }}
            >
              {removingPath === path
                ? <Loader2 className="h-3 w-3 animate-spin" />
                : <Trash2 className="h-3 w-3" />}
            </button>
          )}
        </div>
        {/* 规范文档为该文件登记的说明，窄栏下单独占一行避免挤压文件名 */}
        {desc && (
          <div className="mt-0.5 truncate pl-5 text-[11px] text-maia-text-muted" title={desc}>
            {desc}
          </div>
        )}
      </div>
    )
  }

  return (
    <div data-testid="data-preview-files" className="flex flex-col h-full">
      {!hideHeader && (
        <div className="flex items-center justify-between h-9 px-3 shrink-0 border-b border-maia-border">
          <span className="text-[13px] text-maia-text-muted truncate">数据集文件</span>
          <div className="flex items-center gap-1.5 shrink-0">
            {previewFiles.length > 0 && (
              <span className="text-[12px] text-maia-text-muted">{previewFiles.length} 个</span>
            )}
            {dirPaths.length > 0 && (
              <button
                onClick={toggleAll}
                title={allCollapsed ? '全部展开' : '全部收起'}
                className="text-[11px] px-1.5 h-5 rounded border border-maia-border text-maia-text-muted hover:text-maia-accent hover:border-maia-accent/40 transition-colors"
              >
                {allCollapsed ? '展开' : '收起'}
              </button>
            )}
          </div>
        </div>
      )}

      {dataset && (
        <div className="px-3 py-2 border-b border-maia-border shrink-0">
          <div className="text-[13px] font-medium text-maia-text-heading truncate" title={dataset.name}>
            {dataset.name}
          </div>
        </div>
      )}

      <div className="flex-1 min-h-0 overflow-y-auto p-1.5">
        {previewFiles.length === 0 ? (
          <div className="flex h-full items-center justify-center px-3 text-center text-[12px] text-maia-text-muted">
            正在读取文件列表…
          </div>
        ) : (
          <>
            {/* 根入口：目录树里没有"根"这个节点，没有它就没法从子目录退回全量视图 */}
            <div
              onClick={() => setPreviewDir('')}
              title="显示整个数据集"
              className={`flex items-center gap-1 rounded py-1 pr-1.5 cursor-pointer transition-colors ${
                previewDir === ''
                  ? 'bg-maia-accent-light text-maia-accent'
                  : 'text-maia-text-secondary hover:bg-maia-bg'
              }`}
              style={{ paddingLeft: 2 }}
            >
              <span className="w-3 shrink-0" />
              <FolderOpen className="h-3 w-3 shrink-0 text-amber-400" />
              <span className="min-w-0 flex-1 truncate text-[12px]">全部文件</span>
              <span className="text-[11px] text-maia-text-muted shrink-0">{previewFiles.length}</span>
            </div>
            {tree.children.map(renderNode)}
          </>
        )}
      </div>

      {/* 图片/视频/PDF 等的页内放大预览 */}
      {modalIndex >= 0 && modalFiles.length > 0 && (
        <MediaPreviewModal
          items={modalFiles.map((f) => ({ url: fileUrl(f), name: (f.name as string) || '' }))}
          index={Math.min(modalIndex, modalFiles.length - 1)}
          onIndexChange={setModalIndex}
          onClose={() => setModalIndex(-1)}
        />
      )}
    </div>
  )
}
