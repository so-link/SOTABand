import type { DragEvent } from 'react'
import type { FileTreeNode } from '@/types/workspace'
import { refTokenOf } from '@/types/workspace'
import type { PathRef } from '@/stores/chat-store'

/** 平台文件凭证形态（f_+12hex）；数据集节点是 dataset:<id>，不能当文件参数用 */
const FILE_ID_RE = /^f_[0-9a-f]{12}$/

/** 拖拽源类型：数据集目录 / 数据集内文件 / 平台文件；非树内拖拽为 null */
export type DragRefKind = 'file' | 'dataset' | 'dataset-file'

export interface DraggedPayload {
  /** 拖拽源节点（文件或数据集节点）；text 兜底时是只带凭证的合成节点 */
  node: FileTreeNode | null
  /** 引用类型：决定发送时走「数据集引用」还是「附件」 */
  kind: DragRefKind | null
  /** 最终引用凭证（dataset:<id>[/<rel>] 或 f_<id>） */
  token: string | null
}

/** 按节点自身身份分类：数据集子文件的 fileId 与父目录相同，必须看 type/relPath */
function classifyNode(node: FileTreeNode): DragRefKind | null {
  const token = refTokenOf(node)
  if (!token) return null
  if (node.type === 'directory' && token.startsWith('dataset:')) return 'dataset'
  if (node.type === 'file' && token.startsWith('dataset:')) return 'dataset-file'
  return 'file'
}

/** 从拖拽事件中解析节点（文件或数据集）。
 *  拖拽源是「我的文件」树：写入 application/json（完整节点）与
 *  text/plain（引用凭证），任一命中即可；数据集用 dataset:<id>[/<rel>] 形态。 */
export function extractDraggedPayload(e: DragEvent): DraggedPayload {
  const jsonData = e.dataTransfer.getData('application/json')
  if (jsonData) {
    try {
      const node = JSON.parse(jsonData) as FileTreeNode
      const kind = node ? classifyNode(node) : null
      if (node && kind) {
        return { node, kind, token: refTokenOf(node) }
      }
    } catch {
      /* JSON 损坏时继续走文本兜底，不要直接放弃 */
    }
  }
  const textData = e.dataTransfer.getData('text/plain')?.trim()
  if (textData) {
    // text 兜底只带凭证，名称只能从凭证里推；完整元数据以 JSON 为准。
    const isDataset = textData.startsWith('dataset:')
    const isDatasetFile = isDataset && textData.includes('/')
    return {
      node: {
        id: textData,
        name: isDatasetFile ? textData.slice(textData.lastIndexOf('/') + 1) : textData,
        type: isDataset && !isDatasetFile ? 'directory' : 'file',
        category: 'unknown',
        fileId: textData,
      },
      kind: isDataset ? (isDatasetFile ? 'dataset-file' : 'dataset') : 'file',
      token: textData,
    }
  }
  return { node: null, kind: null, token: null }
}

function collectFileNodes(node: FileTreeNode | null, out: FileTreeNode[] = []): FileTreeNode[] {
  if (!node) return out
  if (node.type === 'file') out.push(node)
  node.children?.forEach((child) => collectFileNodes(child, out))
  return out
}

/** 是否为可解析的文件引用凭证（平台文件 f_<12hex> 或数据集 dataset:...）。 */
export function isValidRefToken(token: string | null | undefined): token is string {
  if (!token) return false
  return FILE_ID_RE.test(token) || (token.startsWith('dataset:') && token.length > 'dataset:'.length)
}

/** 需求描述框内的可读引用标记；凭证留在括号中供后端解析文件内容。 */
export function formatFileRefMarker(
  node: FileTreeNode,
  kind: DragRefKind,
  token: string,
): string {
  const label = kind === 'dataset' ? '数据集' : '文件'
  return `[${label}: ${node.name} (${token})]`
}

/** OS 文件拖入：上传到「我的文件」，返回本次新增且带 file_id 的节点。 */
export async function uploadDroppedOsFiles(files: FileList): Promise<FileTreeNode[]> {
  const { useFileTreeStore } = await import('@/stores/file-tree-store')
  const beforeIds = new Set(collectFileNodes(useFileTreeStore.getState().root).map((n) => n.id))
  await useFileTreeStore.getState().uploadFiles(files)
  // uploadFiles 只负责入库不返回新节点，故用「上传前后的差集」取回新增项
  return collectFileNodes(useFileTreeStore.getState().root).filter(
    (n) => !beforeIds.has(n.id) && n.fileId && FILE_ID_RE.test(n.fileId),
  )
}

/** OS 文件拖入：先上传到「我的文件」，再把新增文件作为引用记入对话 */
export async function attachDroppedOsFiles(
  files: FileList,
  addPathRef: (ref: PathRef) => void,
): Promise<void> {
  const added = await uploadDroppedOsFiles(files)
  added.forEach((node) => addPathRef({ name: node.name, fileId: node.fileId as string, kind: 'file' }))
}
