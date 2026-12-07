/**
 * 数据集预览的文件清单 → 目录树。
 *
 * 后端 `/api/data/{id}/preview` 与 `/files` 返回的是**平铺**文件列表，
 * 每项带 `path`（数据集内相对路径，可能含子目录）与 `name`（basename）。
 * 中栏与右栏都需要目录层级，但两边的用法不同：
 *
 * - 右栏要整棵树（可折叠浏览）；
 * - 中栏只要「当前目录的直接子目录」，用于目录卡片与面包屑。
 *
 * 两个组件共用本模块，避免各写一份 split('/') 导致边界处理不一致。
 *
 * 实现约束（重要）：树的文件节点持有**原始文件对象**的引用（`file` 字段），
 * 不要复制。右栏的选中态靠 `tableFiles.indexOf(f)` 判定，一旦复制，
 * indexOf 恒为 -1，点击文件不会切换中栏预览。
 */

export type PreviewFile = Record<string, unknown>

export interface PreviewTreeNode {
  /** dir = 目录，file = 文件 */
  type: 'dir' | 'file'
  /** 本层级显示名（目录名或文件名） */
  name: string
  /** 数据集内相对路径；根目录为空串 */
  path: string
  /** 缩进层级，根为 0 */
  depth: number
  children: PreviewTreeNode[]
  /** 仅 type==='file'：指向 previewFiles 里的原对象，供 indexOf 使用 */
  file?: PreviewFile
  /** 目录下的文件总数（含子目录）；文件节点为 1 */
  fileCount: number
  /** 目录下总字节数；文件节点为自身大小 */
  totalSize: number
}

export function filePathOf(file: PreviewFile): string {
  const raw = (file.path as string) || (file.name as string) || ''
  // Windows 后端用 str(Path.relative_to()) 生成 path，分隔符是反斜杠。
  // 统一成正斜杠再 split，否则整条路径会被当成一个目录名。
  return raw.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
}

export function fileNameOf(file: PreviewFile): string {
  return (file.name as string) || filePathOf(file).split('/').pop() || ''
}

export function fileSizeOf(file: PreviewFile): number {
  const n = file.size
  return typeof n === 'number' && Number.isFinite(n) ? n : 0
}

/** 相对路径的父目录；根目录下的文件返回空串 */
export function dirOfPath(path: string): string {
  const i = path.lastIndexOf('/')
  return i < 0 ? '' : path.slice(0, i)
}

function makeDirNode(name: string, path: string, depth: number): PreviewTreeNode {
  return { type: 'dir', name, path, depth, children: [], fileCount: 0, totalSize: 0 }
}

function sortChildren(nodes: PreviewTreeNode[]): void {
  nodes.sort((a, b) => {
    if (a.type !== b.type) return a.type === 'dir' ? -1 : 1
    return a.name.localeCompare(b.name)
  })
  for (const n of nodes) {
    if (n.children.length) sortChildren(n.children)
  }
}

/** 自底向上累加文件数与体积 */
function accumulate(node: PreviewTreeNode): { count: number; size: number } {
  if (node.type === 'file') {
    return { count: 1, size: node.totalSize }
  }
  let count = 0
  let size = 0
  for (const child of node.children) {
    const r = accumulate(child)
    count += r.count
    size += r.size
  }
  node.fileCount = count
  node.totalSize = size
  return { count, size }
}

/** 平铺文件列表 → 目录树（根节点 path 为空串） */
export function buildPreviewTree(files: PreviewFile[]): PreviewTreeNode {
  const root = makeDirNode('', '', 0)
  const dirs = new Map<string, PreviewTreeNode>([['', root]])

  const ensureDir = (dirPath: string): PreviewTreeNode => {
    const hit = dirs.get(dirPath)
    if (hit) return hit
    const parent = ensureDir(dirOfPath(dirPath))
    const node = makeDirNode(dirPath.split('/').pop() || dirPath, dirPath, parent.depth + 1)
    parent.children.push(node)
    dirs.set(dirPath, node)
    return node
  }

  for (const file of files) {
    const path = filePathOf(file)
    if (!path) continue
    const parent = ensureDir(dirOfPath(path))
    parent.children.push({
      type: 'file',
      name: fileNameOf(file),
      path,
      depth: parent.depth + 1,
      children: [],
      // 原对象引用，勿改为展开复制（见文件头说明）
      file,
      fileCount: 1,
      totalSize: fileSizeOf(file),
    })
  }

  accumulate(root)
  sortChildren(root.children)
  return root
}

/** 统一字节数显示，避免各组件各写一份 */
export function formatBytes(n: number): string {
  if (!n) return '0 B'
  if (n < 1024) return `${n} B`
  if (n < 1048576) return `${(n / 1024).toFixed(0)} KB`
  if (n < 1073741824) return `${(n / 1048576).toFixed(1)} MB`
  return `${(n / 1073741824).toFixed(2)} GB`
}
