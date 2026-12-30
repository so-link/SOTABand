import type { AgentGovernanceMeta, ToolGovernanceMeta } from '@/types/resources'

// 仅提交作者改动的属性。正文编辑和旧页面不会回写过时的授权、上限或兼容字段。
export function governanceChanges<T extends AgentGovernanceMeta | ToolGovernanceMeta>(
  current: T,
  baseline: T,
): Partial<T> {
  const changes: Partial<T> = {}
  for (const key of Object.keys(current) as (keyof T)[]) {
    if (JSON.stringify(current[key]) !== JSON.stringify(baseline[key])) changes[key] = current[key]
  }
  return changes
}

// 只隐藏服务端自动写入文档头的单行 JSON。保留手写 YAML、示例代码和其他文档内容。
// 保存时后端用合并后的配置重新生成这一行。
export function specForEditor(md: string) {
  if (!/^---[ \t]*\r?\n/.test(md)) return md
  return md.replace(/^---[ \t]*\r?\n([\s\S]*?)^---[ \t]*(?:\r?\n|$)/m, (header) =>
    header.replace(/^governance: \{[^\r\n]*\}\r?\n/gm, ''),
  )
}
