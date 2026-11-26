/** V6 代码流程图（后端 AST 调用图） */

export interface FlowchartNode {
  id: string
  label: string
  kind: 'entry' | 'function' | 'external'
  detail?: string
}

export interface FlowchartEdge {
  from: string
  to: string
  label?: string
}

export interface FlowchartGraph {
  available: boolean
  reason?: string
  entry?: string
  nodes?: FlowchartNode[]
  edges?: FlowchartEdge[]
  mermaid?: string
  truncated?: boolean
  cached?: boolean
}
