import { useState, useEffect, useCallback, useRef } from 'react'
import { Database, Image, Loader2, ChevronLeft, ChevronRight, Plus, Package, FileText, Download, FolderPlus, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardBody } from '@/components/ui/card'
import { cn } from '@/lib/utils'
import { useResourceStore } from '@/stores/resource-store'
import { useUIStore } from '@/stores/ui-store'
import { useAuthStore } from '@/stores/auth-store'
import { DataTablePreview } from './DataTablePreview'
import { MarkdownPreview } from './MarkdownPreview'
import { TextPreview } from './TextPreview'
import { datasetFileUrl } from '@/types/workspace'
import { authedUrl } from '@/services/api/auth'
import { MediaPreviewModal } from '@/components/ui/media-preview-modal'
import { filePathOf } from '@/lib/preview-file-tree'
import { PreviewWithSidebar } from './PreviewWithSidebar'
import { dataApi } from '@/services/api/data'
import type { DataResource } from '@/types/resources'

const BASE_URL = ''
const IMAGE_EXTENSIONS = new Set(['jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'svg', 'tiff', 'tif', 'ico'])
const PAGE_SIZE_OPTIONS = [8, 16, 24, 32, 48]

function isImageFile(file: Record<string, unknown>): boolean {
  const fmt = ((file.format as string) || '').toLowerCase()
  const name = ((file.name as string) || '').toLowerCase()
  return IMAGE_EXTENSIONS.has(fmt) || IMAGE_EXTENSIONS.has(name.split('.').pop() || '')
}

export function DataPreviewView({ datasetId }: { datasetId?: string }) {
  const selectedResource = useResourceStore((s) => s.selectedResource)
  const cachedDataset = useResourceStore((s) => s.cachedDatasetForDetail)
  const dataResources = useResourceStore((s) => s.dataResources)
  const selectResource = useResourceStore((s) => s.selectResource)
  const { setActiveView } = useUIStore()
  // 优先按视图 ID 定位数据集：每个数据集独立标签，刷新后仍可按 ID 恢复；
  // 列表尚未加载时退回缓存的同一数据集；无 ID 的旧入口退回到当前选中资源。
  const dataset = datasetId
    ? (dataResources.find((d) => d.id === datasetId) as DataResource | undefined)
      ?? (cachedDataset?.id === datasetId ? cachedDataset : null)
    : (selectedResource?.type === 'data' ? (selectedResource as DataResource) : cachedDataset)
  const [loading, setLoading] = useState(false)
  const [detail, setDetail] = useState<Record<string, unknown> | null>(null)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(16)
  // 当前预览的 CSV / Markdown 下标存在共享 store 中：
  // 右栏「数据集文件」列表点选文件即可切换中栏预览。
  // 中栏展示哪个目录、哪个文件，全部由右栏驱动（右栏是唯一导航入口）
  const previewDir = useResourceStore((s) => s.previewDir)
  const activeImagePath = useResourceStore((s) => s.activeImagePath)
  const activeCsvPath = useResourceStore((s) => s.activeCsvPath)
  const activeMdPath = useResourceStore((s) => s.activeMdPath)
  const activeTextPath = useResourceStore((s) => s.activeTextPath)
  const setActivePath = useResourceStore((s) => s.setActivePath)
  const setPreviewFiles = useResourceStore((s) => s.setPreviewFiles)
  const refreshPreviewFiles = useResourceStore((s) => s.refreshPreviewFiles)
  const setPreviewEditable = useResourceStore((s) => s.setPreviewEditable)
  const requestPreviewRefresh = useResourceStore((s) => s.requestPreviewRefresh)
  const updateDatasetMeta = useResourceStore((s) => s.updateDatasetMeta)
  const previewReloadToken = useResourceStore((s) => s.previewReloadToken)
  // MD 文档（说明文档 / spec）默认收起，只显示数据预览，与工具详情一致
  const [showDoc, setShowDoc] = useState(false)
  // 图片放大预览：模态框内可跨页翻页，-1 表示未打开
  const [previewImage, setPreviewImage] = useState(-1)
  // 数据集对象增删：文件/文件夹选择器 + 上传中/失败提示
  const fileInputRef = useRef<HTMLInputElement>(null)
  const dirInputRef = useRef<HTMLInputElement>(null)
  const loadedDatasetIdRef = useRef<string | null>(null)
  const [uploading, setUploading] = useState(false)
  const [editError, setEditError] = useState('')

  // <input type="file"> 的「选文件」「选文件夹」互斥，用两个隐藏 input 共用入口。
  // 目录 input 是 detail.editable 为真后才条件渲染的，不能放在组件挂载时跑一次的
  // useEffect 里设 webkitdirectory（那时 ref 还是 null，属性会永远缺失、对话框退化成
  // 选文件）。挂载瞬间由 ref 回调赋值：无论何时/切换数据集后重新挂载都能生效。
  const setDirInputRef = useCallback((el: HTMLInputElement | null) => {
    dirInputRef.current = el
    if (el) el.webkitdirectory = true
  }, [])

  const activeDatasetId = dataset?.id

  useEffect(() => {
    if (!activeDatasetId) return
    const isRefresh = loadedDatasetIdRef.current === activeDatasetId
    let cancelled = false
    if (!isRefresh) {
      setPage(1)
      // 换数据集时关掉图片模态框，避免下标停在上一个数据集的图片上
      setPreviewImage(-1)
      // 先清空上一数据集的文件清单，避免右栏短暂显示旧数据集的文件
      setPreviewFiles(activeDatasetId, [])
      setLoading(true)
    }
    fetch(`${BASE_URL}/api/data/${activeDatasetId}/preview`)
      .then(r => r.json())
      .then(d => {
        if (cancelled) return
        setDetail(d)
        // 文件清单发布到 store，右栏据此渲染文件列表
        const files = (d?.files as Array<Record<string, unknown>>) || []
        if (isRefresh) refreshPreviewFiles(activeDatasetId, files)
        else {
          setPreviewFiles(activeDatasetId, files)
          loadedDatasetIdRef.current = activeDatasetId
        }
        setPreviewEditable(Boolean(d?.editable), String(d?.editable_reason || ''))
        if (d?.dataset && typeof d.dataset === 'object') {
          updateDatasetMeta(activeDatasetId, d.dataset as Record<string, unknown>)
        }
        setLoading(false)
      })
      .catch(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [activeDatasetId, previewReloadToken, setPreviewFiles, refreshPreviewFiles, setPreviewEditable, updateDatasetMeta])

  const doAddObjects = async (items: Array<{ file: File; relPath?: string }>) => {
    if (!dataset || items.length === 0) return
    setUploading(true)
    setEditError('')
    try {
      await dataApi.addFiles(dataset.id, items)
      requestPreviewRefresh()
    } catch (e) {
      setEditError(e instanceof Error ? e.message : String(e))
    } finally {
      setUploading(false)
    }
  }

  const handleAddFilesChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const list = e.target.files
    if (list?.length) await doAddObjects(Array.from(list).map((file) => ({ file })))
    e.target.value = ''
  }

  const handleAddFolderChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const list = e.target.files
    if (list?.length) {
      // webkitRelativePath 首段是用户选中的文件夹名，保留它维持目录结构
      await doAddObjects(Array.from(list).map((file) => ({ file, relPath: file.webkitRelativePath || file.name })))
    }
    e.target.value = ''
  }

  if (!dataset) {
    // 空态：充分利用中栏空间。有数据集则列出供选择；没有则引导创建/管理。
    return (
      <div className="flex flex-col items-center justify-center h-full text-maia-text-muted gap-4 p-6">
        <Database className="h-12 w-12 opacity-20" />
        {dataResources.length > 0 ? (
          <>
            <p className="text-sm">选择一个数据集查看预览</p>
            <div className="w-full max-w-md space-y-1">
              {dataResources.map((d) => (
                <button
                  key={d.id}
                  onClick={() => selectResource(d)}
                  className="w-full flex items-center gap-2 px-3 py-2 rounded border border-maia-border bg-maia-bg hover:border-maia-accent/40 hover:bg-maia-sidebar-hover text-left transition-colors"
                >
                  <Database className="h-3.5 w-3.5 text-blue-500 shrink-0" />
                  <span className="text-[13px] text-maia-text truncate flex-1">{d.name}</span>
                  {d.format && (
                    <Badge variant="default" className="text-[11px] shrink-0">{d.format.toUpperCase()}</Badge>
                  )}
                </button>
              ))}
            </div>
          </>
        ) : (
          <>
            <div className="text-center">
              <p className="text-sm text-maia-text-heading font-medium">暂无数据集</p>
              <p className="text-[12px] mt-1">创建数据集或从数据集仓库导入后，在此查看预览</p>
            </div>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                className="gap-1.5"
                onClick={() => {
                  if (!useAuthStore.getState().requireLogin()) return
                  setActiveView('dataset-editor')
                }}
              >
                <Plus className="h-3.5 w-3.5" />
                新建数据集
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="gap-1.5"
                onClick={() => setActiveView('dataset-repository')}
              >
                <Package className="h-3.5 w-3.5" />
                数据集仓库
              </Button>
            </div>
          </>
        )}
      </div>
    )
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-full">
        <Loader2 className="h-5 w-5 animate-spin text-maia-text-muted" />
      </div>
    )
  }

  const files = (detail?.files as Array<Record<string, unknown>>) || []
  const specMd = (detail?.spec_md as string) || ''

  // 中栏只展示右栏当前选中的目录。按**前缀**过滤而不是直接父目录：
  // 点 train/ 时要能同时看到 train/images/*.jpg 与 train/labels/*.txt，
  // 否则 train/ 下只有子目录、没有直属文件，点进去会是空的。
  // previewDir 为空（根）时不过滤，保持全量视图。
  // 四类文件都从 dirFiles 派生，选中项用相对路径在该子集里定位：
  // 用下标会在「全量」和「当前目录子集」两套数组间错位。
  const dirPrefix = previewDir ? `${previewDir}/` : ''
  const dirFiles = dirPrefix ? files.filter((f) => filePathOf(f).startsWith(dirPrefix)) : files
  const imageFiles = dirFiles.filter(isImageFile)
  // 可表格化的格式统一走后端 /table 接口，中栏表格布局对各类格式保持一致
  const tableFiles = dirFiles.filter(f => ['csv', 'tsv', 'xlsx', 'xls', 'parquet', 'pq'].includes(((f.format as string) || '').toLowerCase()))
  const mdFiles = dirFiles.filter(f => ((f.format as string) || '').toLowerCase() === 'md')
  const textFiles = dirFiles.filter(f => ['json', 'jsonl', 'txt'].includes(((f.format as string) || '').toLowerCase()))

  /** 路径 → 该子集下标；切换目录后原选中项不在本目录时退回第一个 */
  const indexOfPath = (list: Array<Record<string, unknown>>, path: string) => {
    const i = list.findIndex((f) => filePathOf(f) === path)
    return i >= 0 ? i : 0
  }
  const csvIdx = indexOfPath(tableFiles, activeCsvPath)
  const mdIdx = indexOfPath(mdFiles, activeMdPath)
  const textIdx = indexOfPath(textFiles, activeTextPath)

  // 分页
  const totalPages = Math.max(1, Math.ceil(imageFiles.length / pageSize))
  const safePage = Math.min(page, totalPages)
  const pageImages = imageFiles.slice((safePage - 1) * pageSize, safePage * pageSize)

  return (
    <div data-testid="data-preview" className="flex flex-col h-full bg-maia-surface">
      {/* Header：第一行身份与统计，第二行文档工具条（与工具详情页对齐） */}
      <div className="shrink-0 border-b border-maia-border bg-maia-bg/40">
        <div className="flex items-center gap-2 px-4 h-11 min-w-0">
          <Database className="h-4 w-4 text-blue-500 shrink-0" />
          <span data-testid="data-preview-title" className="text-[14px] font-semibold text-maia-text-heading truncate min-w-0">{dataset.name}</span>
          <Badge variant="success" className="shrink-0">v{dataset.version}</Badge>
          <Badge variant="accent" className="shrink-0">{dataset.format?.toUpperCase()}</Badge>
          <div className="ml-auto flex items-center gap-2 shrink-0">
            <div className="flex items-center gap-2 text-[12px] text-maia-text-muted">
              {files.length > 0 && <span>{files.length} 个文件</span>}
              {imageFiles.length > 0 && <span>· {imageFiles.length} 张图片</span>}
              {dataset.fileSize > 0 && (
                <span>
                  {dataset.fileSize > 1048576 ? `${(dataset.fileSize / 1048576).toFixed(1)} MB` : `${(dataset.fileSize / 1024).toFixed(1)} KB`}
                </span>
              )}
            </div>
            {detail?.editable === true && (
              <>
                <input ref={fileInputRef} type="file" multiple className="hidden" data-testid="data-preview-add-files-input" onChange={handleAddFilesChange} />
                <input ref={setDirInputRef} type="file" multiple className="hidden" data-testid="data-preview-add-folder-input" onChange={handleAddFolderChange} />
                <button
                  data-testid="data-preview-add-files"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={uploading}
                  className="inline-flex items-center gap-1 h-7 px-2.5 rounded text-[12px] whitespace-nowrap border border-maia-border text-maia-text-secondary hover:text-maia-accent hover:border-maia-accent/40 disabled:opacity-50 transition-colors shrink-0"
                  title="向数据集添加文件（可多选）"
                >
                  {uploading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
                  添加对象
                </button>
                <button
                  data-testid="data-preview-add-folder"
                  onClick={() => dirInputRef.current?.click()}
                  disabled={uploading}
                  className="inline-flex items-center gap-1 h-7 px-2.5 rounded text-[12px] whitespace-nowrap border border-maia-border text-maia-text-secondary hover:text-maia-accent hover:border-maia-accent/40 disabled:opacity-50 transition-colors shrink-0"
                  title="向数据集添加文件夹（保留目录结构）"
                >
                  <FolderPlus className="h-3.5 w-3.5" />
                  添加文件夹
                </button>
              </>
            )}
            {detail && detail.editable === false && (
              <span
                data-testid="data-preview-readonly"
                className="inline-flex items-center h-7 px-2.5 rounded text-[12px] whitespace-nowrap border border-maia-border text-maia-text-muted cursor-help shrink-0"
                title={String(detail.editable_reason || '')}
              >
                只读
              </span>
            )}
            <a
              href={`${BASE_URL}/api/data/${encodeURIComponent(dataset.id)}/archive`}
              className="inline-flex items-center gap-1.5 h-7 px-2.5 rounded text-[12px] whitespace-nowrap border border-transparent text-maia-text-muted hover:bg-maia-sidebar-hover hover:text-maia-text transition-colors shrink-0"
              title="打包下载数据集全部文件（zip）"
            >
              <Download className="h-3.5 w-3.5" />
              打包下载
            </a>
          </div>
        </div>

        {editError && (
          <div data-testid="data-preview-edit-error" className="flex items-center gap-2 px-3 h-8 border-t border-maia-border/60 text-[12px] text-maia-danger">
            <span className="truncate flex-1" title={editError}>{editError}</span>
            <button onClick={() => setEditError('')} className="shrink-0 hover:text-maia-text" title="关闭">
              <X className="h-3 w-3" />
            </button>
          </div>
        )}

        {(specMd || mdFiles.length > 0) && (
          <div className="flex items-center gap-1 px-3 h-9 border-t border-maia-border/60 overflow-x-auto">
            <button
              onClick={() => setShowDoc(v => !v)}
              className={cn(
                'inline-flex items-center gap-1.5 h-7 px-2.5 rounded text-[12px] whitespace-nowrap border transition-colors shrink-0',
                showDoc
                  ? 'bg-maia-accent-light text-maia-accent border-maia-accent-border'
                  : 'text-maia-text-muted border-transparent hover:bg-maia-sidebar-hover hover:text-maia-text',
              )}
            >
              <FileText className="h-3.5 w-3.5" />
              {showDoc ? '收起 MD 文档' : 'MD 文档'}
            </button>
          </div>
        )}
      </div>

      <div className="flex-1 min-h-0 overflow-auto">
        {/* 单栏宽度与工具详情（max-w-2xl）对齐；表格预览不在此列，见下方满宽区块。
            empty:hidden：纯表格数据集时本容器无子节点，不留空白高度 */}
        <div className="p-4 max-w-4xl mx-auto space-y-4 w-full empty:hidden">
        {/* 当前目录没有任何文件：明确提示，否则整块空白 */}
        {dirFiles.length === 0 && (
          <div className="text-center py-10 text-[12px] text-maia-text-muted">
            {previewDir ? `「${previewDir}」下没有文件` : '这个数据集没有文件'}
          </div>
        )}

        {/* Image gallery。目录结构只在右栏展示，中栏不重复列目录：
            两边都能点选文件会造成「中栏显示 A、右栏选中 B」的错位 */}
        {imageFiles.length > 0 && (
          <Card className="border-maia-border">
            <CardBody>
              <PreviewWithSidebar
                files={imageFiles}
                activePath={activeImagePath}
                onSelect={(p) => {
                  // 只选中 + 翻到该图所在页，不直接弹窗：否则模态框会盖住列表，
                  // 用户看不到"当前选中哪一项"
                  const i = imageFiles.findIndex((f) => filePathOf(f) === p)
                  if (i >= 0) setPage(Math.floor(i / pageSize) + 1)
                  setActivePath('image', p)
                }}
              >
              <div className="flex items-center justify-between mb-3">
                <div className="flex items-center gap-1.5">
                  <Image className="h-3.5 w-3.5 text-amber-400" />
                  <span className="text-[13px] font-medium text-maia-text-secondary">
                    图片预览（共 {imageFiles.length} 张）
                  </span>
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-[12px] text-maia-text-muted">每页</span>
                  <select
                    value={pageSize}
                    onChange={e => { setPageSize(Number(e.target.value)); setPage(1); setActivePath('image', '') }}
                    className="h-6 rounded border border-maia-border bg-maia-bg text-[12px] text-maia-text px-1 outline-none focus:border-maia-accent/40"
                  >
                    {PAGE_SIZE_OPTIONS.map(n => (
                      <option key={n} value={n}>{n} 张</option>
                    ))}
                  </select>
                  <div className="flex items-center gap-1 ml-2">
                    <Button
                      size="sm" variant="outline"
                      className="h-6 w-6 p-0"
                      disabled={safePage <= 1}
                      // 翻页后原来选中的图不在当前页，清掉选中避免"高亮消失但状态还在"
                      onClick={() => { setPage(p => Math.max(1, p - 1)); setActivePath('image', '') }}
                    >
                      <ChevronLeft className="h-3 w-3" />
                    </Button>
                    <span className="text-[12px] text-maia-text-muted min-w-[40px] text-center">
                      {safePage}/{totalPages}
                    </span>
                    <Button
                      size="sm" variant="outline"
                      className="h-6 w-6 p-0"
                      disabled={safePage >= totalPages}
                      onClick={() => { setPage(p => Math.min(totalPages, p + 1)); setActivePath('image', '') }}
                    >
                      <ChevronRight className="h-3 w-3" />
                    </Button>
                  </div>
                </div>
              </div>

              <div className="grid grid-cols-4 gap-2">
                {pageImages.map((img, i) => {
                  // 统一走 preview-file-tree 的路径归一：Windows 后端返回的 path
                  // 可能带反斜杠，直接拼 URL 会编码成 %5C
                  const imgRel = filePathOf(img)
                  // <img> 原生请求：追加 ?auth_token= 供多用户模式鉴权
                  const imgUrl = imgRel ? authedUrl(datasetFileUrl(dataset.id, imgRel)) : ''
                  const globalIdx = (safePage - 1) * pageSize + i
                  return (
                    <div
                      key={imgRel || i}
                      className={`aspect-square rounded border overflow-hidden group cursor-pointer hover:border-maia-accent/40 transition-colors ${
                        imgRel === activeImagePath
                          ? 'border-maia-accent ring-1 ring-maia-accent bg-maia-bg'
                          : 'border-maia-border bg-maia-bg'
                      }`}
                      title={`点击放大预览 · ${imgRel}`}
                      onClick={() => {
                        if (imgUrl) setPreviewImage(globalIdx)
                      }}
                    >
                      {imgUrl ? (
                        <div className="w-full h-full flex items-center justify-center">
                          <img
                            data-testid="data-preview-image"
                            src={imgUrl}
                            alt={imgRel}
                            className="max-w-full max-h-full object-contain"
                            loading="lazy"
                            onError={(e) => {
                              const el = e.currentTarget
                              el.style.display = 'none'
                              const parent = el.parentElement
                              if (parent) {
                                parent.innerHTML = `<div class="flex flex-col items-center justify-center gap-1 text-maia-text-muted"><svg class="h-6 w-6 opacity-30" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg><span class="text-[12px]">加载失败</span></div>`
                              }
                            }}
                          />
                        </div>
                      ) : (
                        <div className="w-full h-full flex flex-col items-center justify-center gap-1 text-maia-text-muted">
                          <Image className="h-6 w-6 opacity-30" />
                          <span className="text-[12px]">{img.name as string}</span>
                        </div>
                      )}
                      <div className="absolute bottom-0 left-0 right-0 bg-black/60 px-1.5 py-0.5 opacity-0 group-hover:opacity-100 transition-opacity">
                        <span className="text-[11px] text-white truncate block">{img.name as string}</span>
                      </div>
                    </div>
                  )
                })}
              </div>
              </PreviewWithSidebar>
            </CardBody>
          </Card>
        )}

        {/* Markdown 文档：展开时位于预览表格上方，与工具详情（文档在上、代码在下）对齐 */}
        {showDoc && mdFiles.length > 0 && (
          <MarkdownPreview
            datasetId={dataset.id}
            mdFiles={mdFiles}
            activeIndex={mdIdx}
            onActiveChange={(i) => {
              const f = mdFiles[i]
              if (f) setActivePath('md', filePathOf(f))
            }}
          />
        )}

        {showDoc && specMd && (
          <Card data-testid="data-preview-spec" className="border-maia-border">
            <CardBody>
              <pre className="text-[13px] font-mono leading-[22px] text-maia-text whitespace-pre-wrap">
                {specMd.slice(0, 3000)}
              </pre>
            </CardBody>
          </Card>
        )}
        </div>

        {/* 表格预览：CSV / Excel / Parquet 统一表格组件，布局一致。
            宽度与「我的文件」CSV 预览（max-w-5xl）对齐撑满中栏，
            不受上方文档区 max-w-2xl 单栏约束；上下留 p-6 同款边距 */}
        {tableFiles.length > 0 && (
          <div className="p-6 max-w-5xl mx-auto w-full">
            <DataTablePreview
              datasetId={dataset.id}
              tableFiles={tableFiles}
              activeIndex={csvIdx}
              onActiveChange={(i) => {
                const f = tableFiles[i]
                if (f) setActivePath('csv', filePathOf(f))
              }}
            />
          </div>
        )}

        {/* JSON / TXT 纯文本预览。
            不再用 pt-0：该目录没有图片/MD 时文本块就是第一块，pt-0 会顶到边 */}
        {textFiles.length > 0 && (
          <div className="p-4 max-w-4xl mx-auto w-full">
            <TextPreview
              datasetId={dataset.id}
              textFiles={textFiles}
              activeIndex={textIdx}
              onActiveChange={(i) => {
                const f = textFiles[i]
                if (f) setActivePath('text', filePathOf(f))
              }}
            />
          </div>
        )}
      </div>

      {/* 图片放大预览（页内模态框，跨页连续翻页）。
          不做过滤：数组下标必须与画廊 globalIdx 一一对应，否则翻页会错位 */}
      {previewImage >= 0 && imageFiles.length > 0 && (
        <MediaPreviewModal
          items={imageFiles.map((img) => {
            const rel = filePathOf(img)
            return { url: rel ? authedUrl(datasetFileUrl(dataset.id, rel)) : '', name: rel }
          })}
          index={Math.min(previewImage, imageFiles.length - 1)}
          onIndexChange={(i) => {
            setPreviewImage(i)
            // 模态框翻页同步右栏/网格的选中态，避免"看的是第 5 张、右边高亮第 1 张"
            const f = imageFiles[i]
            if (f) setActivePath('image', filePathOf(f))
          }}
          onClose={() => setPreviewImage(-1)}
        />
      )}
    </div>
  )
}
