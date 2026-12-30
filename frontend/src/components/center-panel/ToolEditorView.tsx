import type { ResourceContract } from '@/types/graph'
import { InputFields } from './SchemeRunDialog'
import { initialValues, readFields } from '@/types/graph'
import { ContractSummary } from './ContractSummary'
import { useContract } from '@/hooks/use-contract'
import { requiresGateway } from '@/types/resources'
import { DebugSettings, ToolGovernance } from './GovernancePanel'
import { useState, useEffect, useRef, useCallback, type KeyboardEvent } from 'react'
import { Highlight, themes } from 'prism-react-renderer'
import { createPortal } from 'react-dom'
import {
  Wrench, ArrowRight, ArrowLeft, CheckCircle2, XCircle,
  Loader2, FileCode, Play, Rocket, Tag, Plus, X, Save,
  FileText, Sparkles,
  Database, ChevronRight, ChevronDown,
} from 'lucide-react'
import { DataFilePicker } from '@/components/ui/data-file-picker'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardBody } from '@/components/ui/card'

import { useUIStore } from '@/stores/ui-store'
import { useAuthStore } from '@/stores/auth-store'
import { useResourceStore } from '@/stores/resource-store'
import { useToolEditorStore, DRAFT_TOOL_ID } from '@/stores/tool-editor-store'
import {
  extractDraggedPayload,
  formatFileRefMarker,
  isValidRefToken,
  uploadDroppedOsFiles,
} from '@/lib/file-dnd'
import { useTabIndent } from '@/hooks/use-tab-indent'
import { useSaveShortcut } from '@/hooks/use-save-shortcut'
import { useStickToBottom } from '@/hooks/use-stick-to-bottom'
import { confirmDialog } from '@/components/ui/confirm-dialog'
import { SpecOutlineView } from './SpecOutlineView'
import { TableEditView } from './TableEditView'
import type { SpecOutline, SpecTable } from '@/types/spec-outline'

// ── 可拖拽分割面板 ──

function ResizeHandle({ onResize }: { onResize: (delta: number) => void }) {
  const handleRef = useRef<HTMLDivElement>(null)

  const onMouseDown = useCallback((e: React.MouseEvent) => {
    e.preventDefault()
    const startY = e.clientY
    const handleMouseMove = (ev: MouseEvent) => {
      onResize(ev.clientY - startY)
    }
    const handleMouseUp = () => {
      document.removeEventListener('mousemove', handleMouseMove)
      document.removeEventListener('mouseup', handleMouseUp)
    }
    document.addEventListener('mousemove', handleMouseMove)
    document.addEventListener('mouseup', handleMouseUp)
  }, [onResize])

  return (
    <div
      ref={handleRef}
      onMouseDown={onMouseDown}
      className="h-1.5 cursor-row-resize bg-maia-border hover:bg-maia-accent/40 transition-colors shrink-0 group relative"
    >
      <div className="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 flex gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
        <div className="w-6 h-0.5 rounded-full bg-maia-accent/50" />
      </div>
    </div>
  )
}

/** 保存状态指示器 + 保存按钮（手动保存，支持 Ctrl/Cmd+S） */
function SaveIndicator() {
  const { saveState, saveError, flushSave } = useToolEditorStore()

  // idle/dirty/saving/saved/error → 文案与配色
  const cfg = {
    idle:   { text: '无改动',   cls: 'text-maia-text-muted', spin: false, canSave: false },
    dirty:  { text: '未保存',   cls: 'text-amber-500',       spin: false, canSave: true  },
    saving: { text: '保存中',   cls: 'text-maia-accent',     spin: true,  canSave: false },
    saved:  { text: '已保存',   cls: 'text-maia-success',    spin: false, canSave: false },
    error:  { text: '保存失败', cls: 'text-maia-danger',     spin: false, canSave: true  },
  }[saveState]

  return (
    <span className="flex items-center gap-2">
      <span className="flex items-center gap-1.5" title={saveError || ''}>
        {cfg.spin && <Loader2 className="h-3 w-3 animate-spin" />}
        <span className={`text-[12px] ${cfg.cls}`}>{cfg.text}</span>
      </span>
      <button
        onClick={() => void flushSave()}
        disabled={!cfg.canSave}
        title="保存 (Ctrl/Cmd+S)"
        className="flex items-center gap-1 text-[12px] px-2 py-0.5 rounded border border-maia-border text-maia-accent hover:bg-maia-accent/10 disabled:opacity-40 disabled:cursor-not-allowed"
      >
        <Save className="h-3 w-3" />
        保存
      </button>
    </span>
  )
}

/**
 * 单步保存按钮：只提交本步的改动。
 *
 * 为什么每步都要有自己的按钮（而不是只靠顶部那个全局保存）：
 * 全局保存一次把需求描述、文档、代码三个字段全部整包提交，
 * 而后端这三个端点互相独立。使用者往往只想留下其中一步的改动——
 * 比如只改了默认参数，不该顺带把还没写完的代码也存了。
 * 按钮在本步无改动时自动禁用，避免空提交。
 */
function PartSaveButton({ part, label = '保存本步' }: { part: 'step1' | 'spec' | 'code'; label?: string }) {
  const savePart = useToolEditorStore((s) => s.savePart)
  const saveState = useToolEditorStore((s) => s.saveState)
  const editingToolId = useToolEditorStore((s) => s.editingToolId)
  const dirty = useToolEditorStore((s) => s.dirtyParts()[part])
  const busy = saveState === 'saving'

  // 新建流程没有可落盘的实体（尚未注册），不显示保存按钮
  if (!editingToolId) return null

  return (
    <button
      onClick={() => void savePart(part)}
      disabled={!dirty || busy}
      title={dirty ? `只保存${label}` : '本步没有改动'}
      className="inline-flex items-center gap-1 text-[12px] px-2.5 py-1 rounded border border-maia-border text-maia-accent hover:bg-maia-accent/10 disabled:opacity-40 disabled:cursor-not-allowed"
    >
      {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Save className="h-3 w-3" />}
      {label}
    </button>
  )
}

export function ToolEditorView() {
  const store = useToolEditorStore()
  const preview = useContract('tool', store.generatedMd)
  const gateway = useResourceStore(s => s.toolResources.find(t => t.id === store.editingToolId)?.deploymentRequiresGateway)
  const setActiveView = useUIStore((s) => s.setActiveView)
  const selectedResource = useResourceStore((s) => s.selectedResource)
  // 代码相对基线是否被手工改动：决定「同步代码改动到文档」是否可用
  const codeDirty = store.generatedCode.trim() !== store.baselineCode.trim()

  // 关闭时应回到"来处"：编辑已有工具 → 回该工具详情页；新建 → 回对话。
  // 直接跳到对话会丢失上下文，尤其是从详情页点「编辑」进来时。
  // Ctrl/Cmd+S 保存（仅编辑已注册工具时有效：新建工具无处可存）
  useSaveShortcut(
    () => { if (store.editingToolId) void store.flushSave() },
    Boolean(store.editingToolId)
  )

  const handleClose = async () => {
    const isEditingExisting = Boolean(store.editingToolId)
    const backTo = isEditingExisting && selectedResource?.type === 'tool' ? 'tool-detail' : 'chat'
    // 有未保存改动时先确认，避免静默丢失
    if (isEditingExisting && store.hasUnsavedChanges()) {
      const ok = await confirmDialog({
        title: '保存改动后关闭？',
        description: '当前工具有未保存的改动。确认会先保存再关闭；保存失败时留在编辑器，不会丢弃改动。',
        confirmText: '保存并关闭',
      })
      if (!ok) return
      // 必须等保存结果再决定去留：此前是 void flushSave() 后立刻 reset()，
      // 保存失败（例如代码没过静态安全审查）也会被 reset 清掉，
      // 使用者的改动既没落盘也没留在界面上，等于静默丢失。
      await store.flushSave()
      if (useToolEditorStore.getState().saveState === 'error') return
    }
    setActiveView(backTo)
    store.reset()
  }

  return (
    <div className="flex flex-col h-full bg-maia-surface">
      {/* Header */}
      <div className="flex items-center justify-between px-4 py-2 border-b border-maia-border bg-maia-bg/50 shrink-0">
        <div className="flex items-center gap-2">
          <Wrench className="h-4 w-4 text-amber-500" />
          <span className="text-sm font-semibold text-maia-text-heading">工具编辑器</span>
          {store.editingToolId && (
            <span className="text-[12px] text-amber-500">
              编辑中：{store.editingToolName || store.editingToolId}
            </span>
          )}
          {store.editingToolId && <SaveIndicator />}
        </div>
        <button
          onClick={handleClose}
          title={store.editingToolId ? '返回该工具详情' : '返回对话'}
          className="text-maia-text-muted hover:text-maia-text text-sm"
        >
          × 关闭
        </button>
      </div>

      {/* Step indicators
          编辑已有工具时步骤条可点击直达：此前只能顺着「描述→审阅→核验→注册」
          走，只想改一行代码也得先「生成代码和测试」，而生成会整份覆写现有代码。
          各步都有独立保存端点后，跳步已无数据风险。
          编辑态不显示第 4 步「注册」——那是新建流程的发布回执页，编辑场景无意义。
          右侧按当前步骤显示对应的保存/同步按钮：各步操作统一收口在工具条，
          不再散落到每步内容区的底部或代码框上方。 */}
      <div className="flex items-center gap-0 px-4 py-2 border-b border-maia-border bg-maia-surface shrink-0">
        {(store.editingToolId ? ([1, 2, 3] as const) : ([1, 2, 3, 4] as const)).map((s, i, arr) => {
          const clickable = Boolean(store.editingToolId)
          return (
            <div key={s} className="flex items-center gap-0">
              <button
                type="button"
                disabled={!clickable}
                onClick={() => clickable && store.setStep(s as 1 | 2 | 3 | 4)}
                title={clickable ? `直接跳到「${['描述', '审阅', '核验', '注册'][i]}」` : '新建流程需按顺序进行'}
                className={`flex items-center gap-1.5 text-[12px] font-medium px-2 py-1 rounded-full transition-colors ${
                  store.step === s ? 'bg-maia-accent text-white' : store.step > s ? 'bg-maia-success/10 text-maia-success' : 'text-maia-text-muted'
                } ${clickable ? 'cursor-pointer hover:bg-maia-accent/10' : 'cursor-default'}`}
              >
                {store.step > s ? <CheckCircle2 className="h-3 w-3" /> : <span className="text-[12px]">{s}</span>}
                {['描述', '审阅', '核验', '注册'][i]}
              </button>
              {i < arr.length - 1 && <div className="w-6 h-[1px] bg-maia-border mx-1" />}
            </div>
          )
        })}
        {store.editingToolId && (
          <div className="ml-auto flex items-center gap-2">
            {store.step === 1 && <PartSaveButton part="step1" label="保存需求描述" />}
            {store.step === 2 && <PartSaveButton part="spec" label="保存文档" />}
            {store.step === 3 && (
              <>
                <button
                  onClick={() => store.syncSpecFromCode()}
                  disabled={!codeDirty || store.isGenerating}
                  title={codeDirty ? '让 AI 依据代码改动更新 MD 文档' : '代码未修改，无需同步'}
                  className="inline-flex items-center gap-1 text-[12px] px-2.5 py-1 rounded border border-maia-border text-maia-accent hover:bg-maia-accent/10 disabled:opacity-40 disabled:cursor-not-allowed"
                >
                  {store.isGenerating && <Loader2 className="h-3 w-3 animate-spin" />}
                  同步代码改动到文档
                </button>
                <PartSaveButton part="code" label="保存代码" />
              </>
            )}
          </div>
        )}
      </div>

      {store.step !== 4 && <ContractSummary {...preview} />}
      {store.step !== 4 && <ToolGovernance
        value={store.governance}
        restricted={requiresGateway(store.governance, gateway)}
        onChange={store.setGovernance}
      />}
      <div className="flex-1 min-h-0 overflow-auto p-4">
        {store.step === 1 && <Step1 />}
        {store.step === 2 && <Step2 />}
        {store.step === 3 && <Step3 contract={preview.contract} />}
        {store.step === 4 && <Step4 />}
      </div>
    </div>
  )
}

function Step1() {
  const {
    description, setDescription, referenceCode, setReferenceCode,
    generateSpec, confirmClarifyRound, editClarifyRound, skipClarify, restartClarify,
    stopGeneration,
    isGenerating, isClarifying, error,
    clarifyRounds, clarifyMaxRounds, setClarifyAnswer, clarifyError,
    clarifyNotice, clarifyFailed, retryClarify,
    clarifyReasoning, clarifyStatus, clarifyChars,
  } = useToolEditorStore()
  const currentRound = clarifyRounds.length
    ? clarifyRounds[clarifyRounds.length - 1]
    : null
  // 转圈行的副文案：阶段提示优先，其次是正文进度（模型不返回思考时仍有反馈）
  const clarifyHint = clarifyStatus
    ? `｜${clarifyStatus}`
    : clarifyChars > 0 ? `（已接收 ${clarifyChars} 字）` : ''
  const isLastRound = clarifyRounds.length >= clarifyMaxRounds
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const BASE = ''
  // 参考代码是 Python，用 4 空格缩进
  const onRefTabIndent = useTabIndent('    ')

  // Autocomplete data
  // 注意：列表为空 ≠ 正在加载。必须用显式状态区分「加载中 / 就绪 / 失败」，
  // 否则后端未启动时 fetch 静默失败，下拉框会永远显示"加载中"误导使用者
  // （曾经的问题是 isLoading 直接用 apiItems.length === 0 判断）。
  const [apiItems, setApiItems] = useState<Array<{name:string,id:string}>>([])
  const [toolItems, setToolItems] = useState<Array<{name:string,id:string}>>([])
  const [apiState, setApiState] = useState<'loading' | 'ready' | 'failed'>('loading')
  const [toolState, setToolState] = useState<'loading' | 'ready' | 'failed'>('loading')
  // 失败细分：network（连不上/超时）与 http（后端在跑但接口异常，如编码 500）。
  // 二者的处置完全不同——前者启动后端，后者查后端日志——不能混成一句话。
  const [apiFailReason, setApiFailReason] = useState('network')
  const [toolFailReason, setToolFailReason] = useState('network')

  // Dropdown state
  const [show, setShow] = useState(false)
  const [filtered, setFiltered] = useState<Array<{name:string,id:string}>>([])
  const [selIdx, setSelIdx] = useState(0)
  const [ddPos, setDdPos] = useState({ top: 0, left: 0 })
  const [trigger, setTrigger] = useState<'@' | '$'>('@')
  const [tRange, setTRange] = useState({ start: 0, end: 0 })
  const [isRefUploading, setIsRefUploading] = useState(false)

  // 拖拽源 WorkspaceFileTree 会写全局 dragKind；ChatView 与本视图互斥挂载，
  // 这里补一份 dragend 清理，避免拖拽态残留到聊天区遮罩。
  useEffect(() => {
    const clear = () => useUIStore.getState().setDragKind(null)
    window.addEventListener('dragend', clear)
    return () => window.removeEventListener('dragend', clear)
  }, [])

  useEffect(() => {
    // 读取后端澄清超时配置，前端按「配置 + 30s」设置兜底；失败沿用默认值
    void useToolEditorStore.getState().loadClarifyTimeout()
    const TIMEOUT_MS = 10000
    // 统一的列表拉取：带超时与失败原因细分，失败走 onFail 而不是静默吞掉。
    // network：连不上（ECONNREFUSED）、超时——后端多半没起；
    // http：后端在跑但接口异常（如 GBK 编码导致的 500）——查后端日志。
    const fetchList = (url: string,
                       onOk: (d: Record<string, unknown>) => void,
                       onFail: (reason: string) => void) => {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS)
      fetch(url, { signal: ctrl.signal })
        .then(r => {
          if (!r.ok) throw { kind: 'http', status: r.status }
          return r.json()
        })
        .then(d => { clearTimeout(timer); onOk(d as Record<string, unknown>) })
        .catch(e => { clearTimeout(timer); onFail(e?.kind === 'http' ? `http:${e.status}` : 'network') })
    }

    fetchList(`${BASE}/api/apis/list`, (d) => {
      const items = ((d.apis||[]) as Array<Record<string,unknown>>).map((a:Record<string,unknown>) => ({name:(a.name as string)||(a.id as string)||'', id:(a.id as string)||''}))
      setApiItems(items)
      setApiState('ready')
    }, (reason) => { setApiFailReason(reason); setApiState('failed') })

    fetchList(`${BASE}/api/tool/list`, (d) => {
      const items = (((d as Record<string,unknown>).tools||[]) as Array<Record<string,unknown>>).map((t:Record<string,unknown>) => ({name:(t.name as string)||(t.id as string)||'', id:(t.id as string)||''}))
      setToolItems(items)
      setToolState('ready')
    }, (reason) => { setToolFailReason(reason); setToolState('failed') })
  }, [])

  function getPos() {
    const ta = textareaRef.current
    if (!ta) return { top: 0, left: 0 }
    const r = ta.getBoundingClientRect()
    return { top: r.bottom + 4, left: r.left }
  }

  function doShow(value: string, pos: number) {
    let trig: '@' | '$' | null = null; let start = -1
    for (let i = pos - 1; i >= 0; i--) {
      if (value[i] === ' ' || value[i] === '\n') break
      if (value[i] === '@' || value[i] === '$') { trig = value[i] as '@' | '$'; start = i; break }
    }
    if (!trig) { setShow(false); return }
    const q = value.substring(start + 1, pos).toLowerCase()
    const src = trig === '@' ? apiItems : toolItems
    const f = q ? src.filter(it => it.name.toLowerCase().includes(q) || it.id.toLowerCase().includes(q)) : src
    setTrigger(trig); setFiltered(f); setSelIdx(0); setTRange({start, end: pos}); setDdPos(getPos()); setShow(true)
  }

  function doSelect(item: {name:string,id:string}) {
    const fmt = trigger === '@' ? `【${item.name}】` : `【【${item.name}】】`
    const before = description.substring(0, tRange.start)
    const after = description.substring(tRange.end)
    const newVal = before + fmt + after
    const newPos = before.length + fmt.length
    setDescription(newVal); setShow(false)
    requestAnimationFrame(() => { const ta = textareaRef.current; if (ta) { ta.focus(); ta.setSelectionRange(newPos, newPos) } })
  }

  function handleChange(e: React.ChangeEvent<HTMLTextAreaElement>) {
    setDescription(e.target.value)
    doShow(e.target.value, e.target.selectionStart)
  }

  function handleKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (!show || filtered.length === 0) return
    if (e.key === 'ArrowDown') { e.preventDefault(); setSelIdx(i => (i + 1) % filtered.length) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setSelIdx(i => (i - 1 + filtered.length) % filtered.length) }
    else if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); if (filtered[selIdx]) doSelect(filtered[selIdx]) }
    else if (e.key === 'Escape') { e.preventDefault(); setShow(false) }
  }

  // 在需求描述光标处插入可读的文件引用标记（凭证随文本保存，后端生成时解析内容）
  const insertRefMarker = (marker: string, pos?: { start: number; end: number }) => {
    const state = useToolEditorStore.getState()
    const cur = state.description
    const start = pos ? Math.min(Math.max(0, pos.start), cur.length) : cur.length
    const end = pos ? Math.min(Math.max(start, pos.end), cur.length) : cur.length
    const prefix = start > 0 && !/\s/.test(cur[start - 1]) ? ' ' : ''
    const inserted = `${prefix}${marker} `
    const newVal = cur.slice(0, start) + inserted + cur.slice(end)
    const newPos = start + inserted.length
    state.setDescription(newVal)
    requestAnimationFrame(() => {
      const ta = textareaRef.current
      if (ta) { ta.focus(); ta.setSelectionRange(newPos, newPos) }
    })
  }

  const handleDescDragOver = (e: React.DragEvent<HTMLTextAreaElement>) => {
    // dragover 必须 preventDefault，否则 drop 不触发；drop 内再区分是否接管
    e.preventDefault()
    e.dataTransfer.dropEffect = 'copy'
  }

  const handleDescDrop = (e: React.DragEvent<HTMLTextAreaElement>) => {
    const busy = isClarifying || isGenerating
    const ta = textareaRef.current
    const pos = {
      start: ta ? ta.selectionStart : description.length,
      end: ta ? ta.selectionEnd : description.length,
    }

    // 1) 「我的文件」树内文件/数据集节点：有效凭证才接管，普通文本拖动保留原生行为
    const payload = extractDraggedPayload(e)
    if (payload.node && payload.token && isValidRefToken(payload.token)) {
      e.preventDefault()
      useUIStore.getState().setDragKind(null)
      if (busy) return
      insertRefMarker(formatFileRefMarker(payload.node, payload.kind ?? 'file', payload.token), pos)
      return
    }

    // 2) OS 文件拖入：先上传进「我的文件」，再插入引用标记（与聊天拖入一致）
    const files = e.dataTransfer.files
    if (files && files.length > 0) {
      e.preventDefault()
      useUIStore.getState().setDragKind(null)
      if (busy) return
      if (!useAuthStore.getState().requireLogin()) return
      setIsRefUploading(true)
      void uploadDroppedOsFiles(files)
        .then((added) => {
          if (!added.length) return
          const markers = added.map((n) => `[文件: ${n.name} (${n.fileId})]`).join(' ')
          insertRefMarker(markers, pos)
        })
        .catch(() => { /* 上传失败由文件树 store 提示，这里不重复报错 */ })
        .finally(() => setIsRefUploading(false))
      return
    }
    // 3) 其他情况（如拖入选中文本）：不 preventDefault，走浏览器原生文本拖放
  }

  // 当前触发符对应的列表与状态
  const acSrc = trigger === '@' ? apiItems : toolItems
  const acState = trigger === '@' ? apiState : toolState
  const acFailReason = trigger === '@' ? apiFailReason : toolFailReason
  // 下拉框可见性：加载中 / 失败 / 就绪但列表为空 时显示提示行；
  // 仅"有数据但无匹配项"时静默收起（保持原行为）
  const showHint = acState !== 'ready' || acSrc.length === 0

  return (
    <div className="max-w-2xl mx-auto">
      <h3 className="text-lg font-semibold text-maia-text-heading mb-2">Step 1: 描述工具需求</h3>
      <p className="text-sm text-maia-text-secondary mb-4">
        用自然语言描述你需要什么工具。输入 <code className="text-maia-accent bg-maia-accent/5 px-1 rounded">@</code> 引用系统 API，输入 <code className="text-maia-accent bg-maia-accent/5 px-1 rounded">$</code> 引用注册工具。
        也可以从左侧「我的文件」拖入参考文件（表格 / PDF / 文档会提取内容，图片会交由视觉模型识别）。
      </p>
      <textarea ref={textareaRef} value={description} onChange={handleChange} onKeyDown={handleKeyDown}
        onDragOver={handleDescDragOver} onDrop={handleDescDrop}
        placeholder='例如: "我需要一个EEG带通滤波器，支持delta/theta/alpha/beta/gamma频段，Butterworth滤波器，输入EDF文件，输出滤波后的EDF文件"'
        rows={15} className="w-full rounded-lg border border-maia-border bg-maia-surface px-4 py-3 text-[13px] outline-none resize-none focus:border-maia-accent/40 placeholder:text-maia-text-muted" />
      {isRefUploading && (
        <div className="mt-1 flex items-center gap-1.5 text-[12px] text-maia-text-muted">
          <Loader2 className="h-3 w-3 animate-spin" />
          正在上传并添加引用文件…
        </div>
      )}
      
      {/* 参考代码输入 */}
      <div className="mt-3">
        <div className="text-[12px] text-maia-text-muted uppercase font-semibold mb-1">参考代码（可选，将完整复制到 MD 执行流程中）</div>
        <textarea value={referenceCode} onChange={e => setReferenceCode(e.target.value)} onKeyDown={onRefTabIndent}
          placeholder="粘贴参考代码..."
          rows={8} className="w-full rounded-lg border border-maia-border bg-maia-bg px-4 py-3 text-[13px] font-mono outline-none resize-none focus:border-maia-accent/40 placeholder:text-maia-text-muted" />
      </div>

      {show && (showHint || filtered.length > 0) && createPortal(
        <div className="fixed z-[9999] w-72 max-h-48 overflow-y-auto rounded-lg border border-maia-border bg-maia-surface shadow-lg py-1" style={{ top: ddPos.top, left: ddPos.left }}>
          {acState === 'failed' ? (
            // 两种失败给不同指引：接口异常时让用户查后端日志（后端明明在跑，
            // 说"请先启动后端"反而误导——正是条目 27 误诊案例的教训）
            acFailReason.startsWith('http:') ? (
              <div className="px-3 py-2 text-[13px] text-maia-danger leading-relaxed">
                后端接口异常（HTTP {acFailReason.slice(5)}）。后端在运行但该接口出错，
                常见原因（编码/权限等）见后端控制台日志。
              </div>
            ) : (
              <div className="px-3 py-2 text-[13px] text-maia-danger leading-relaxed">
                无法连接后端服务（http://localhost:8201）<br />
                <span className="text-[12px] text-maia-text-muted">请先启动后端：uvicorn app.main:app --port 8201</span>
              </div>
            )
          ) : acState === 'loading' ? (
            <div className="px-3 py-2 text-[13px] text-maia-text-muted">加载中...</div>
          ) : acSrc.length === 0 ? (
            <div className="px-3 py-2 text-[13px] text-maia-text-muted">
              {trigger === '@' ? '暂无可用系统 API' : '暂无可用工具'}
            </div>
          ) : filtered.map((item, i) => (
              <button key={item.id} className={`w-full text-left px-3 py-1.5 flex flex-col gap-0 transition-colors ${i === selIdx ? 'bg-maia-accent/10 text-maia-accent' : 'hover:bg-maia-bg text-maia-text'}`}
                onMouseDown={e => { e.preventDefault(); doSelect(item) }}>
                <span className="text-[13px] font-medium truncate">{trigger === '@' ? `【${item.name}】` : `【【${item.name}】】`}</span>
                <span className="text-[12px] text-maia-text-muted truncate">{item.id}</span>
              </button>
            ))}
        </div>, document.body)}
      {/* 澄清判断的模型思考流：复用「生成 MD 文档」同一个面板组件，
          否则 180s 的澄清期间只有一个转圈，看不出模型在做什么 */}
      <ReasoningPanel text={clarifyReasoning} active={isClarifying} />
      {error && <div className="flex items-center gap-1.5 mt-2 text-[13px] text-maia-danger"><XCircle className="h-3 w-3" />{error}</div>}
      {clarifyError && !clarifyFailed && (
        <div className="mt-2 flex items-center gap-2 text-[12px] text-amber-500">
          <span>{clarifyError}</span>
          <button
            type="button"
            onClick={() => void retryClarify()}
            disabled={isClarifying || isGenerating}
            className="text-maia-accent hover:underline disabled:opacity-40"
          >
            重试澄清
          </button>
        </div>
      )}
      {clarifyNotice && <div className="mt-2 text-[12px] text-maia-accent">{clarifyNotice}</div>}

      {clarifyFailed && (
        <div className="mt-4 rounded-lg border border-maia-danger/30 bg-maia-danger/5 p-3">
          <div className="text-[13px] font-medium text-maia-text-heading">澄清没有成功</div>
          <div className="mt-1 text-[12px] text-maia-text-muted">
            {clarifyError || '澄清模型暂时不可用，未能生成澄清问题。'}
          </div>
          <div className="flex justify-end items-center gap-3 mt-3">
            <Button
              variant="outline"
              onClick={() => void retryClarify()}
              disabled={isClarifying || isGenerating}
            >
              重试澄清
            </Button>
            <Button
              onClick={() => void skipClarify()}
              disabled={isClarifying || isGenerating}
            >
              直接生成文档
            </Button>
          </div>
        </div>
      )}

      {/* 已完成轮次：折叠展示，可回改（回改会清空后续轮次） */}
      {clarifyRounds.slice(0, -1).map((round, idx) => (
        <details
          key={idx}
          className="mt-3 rounded-lg border border-maia-border bg-maia-bg/30"
        >
          <summary className="flex items-center justify-between px-3 py-2 cursor-pointer text-[12px] text-maia-text-secondary">
            <span>第 {idx + 1} 轮已确认 {round.questions.length} 项（点击查看）</span>
            <button
              type="button"
              onClick={(e) => {
                e.preventDefault()
                e.stopPropagation()
                void editClarifyRound(idx)
              }}
              className="text-maia-accent hover:underline"
            >
              修改
            </button>
          </summary>
          <div className="px-3 pb-2 space-y-1.5 text-[12px] text-maia-text-muted">
            {round.questions.map((q) => (
              <div key={q.id}>
                <span className="text-maia-text-secondary">问：{q.question}</span>
                <div>答：{round.answers[q.id] || '由系统按最佳实践决定'}</div>
              </div>
            ))}
          </div>
        </details>
      ))}

      {currentRound && (
        <div className="mt-4 rounded-lg border border-maia-accent/30 bg-maia-accent/5 p-3">
          <div className="flex items-center gap-1.5 mb-2 text-[13px] font-medium text-maia-text-heading">
            <Sparkles className="h-3.5 w-3.5 text-maia-accent" />
            第 {clarifyRounds.length} 轮确认（共 {currentRound.questions.length} 项）
            <span className="text-[12px] text-maia-text-muted font-normal">
              最多 {clarifyMaxRounds} 轮；可留空由系统按最佳实践决定
            </span>
          </div>
          <div className="space-y-3">
            {currentRound.questions.map((q) => {
              const answer = currentRound.answers[q.id] || ''
              const isCustom = Boolean(answer) && !q.options.includes(answer)
              const chip = (label: string, value: string) => (
                <button
                  key={label}
                  type="button"
                  onClick={() => setClarifyAnswer(q.id, value)}
                  disabled={isClarifying || isGenerating}
                  className={`px-2 py-0.5 rounded-full border text-[12px] transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                    answer === value
                      ? 'bg-maia-accent text-white border-maia-accent'
                      : 'border-maia-border text-maia-text-secondary hover:border-maia-accent/50'
                  }`}
                >
                  {label}
                </button>
              )
              return (
                <div key={q.id}>
                  <div className="text-[13px] text-maia-text mb-1">{q.question}</div>
                  {q.why && <div className="text-[12px] text-maia-text-muted mb-1">{q.why}</div>}
                  <div className="flex flex-wrap gap-1.5">
                    {q.options.map((opt) => chip(opt, opt))}
                    {chip('按你的判断', '')}
                  </div>
                  {q.allowCustom && (
                    <input
                      value={isCustom ? answer : ''}
                      onChange={(e) => setClarifyAnswer(q.id, e.target.value)}
                      disabled={isClarifying || isGenerating}
                      placeholder="或输入你的回答…"
                      className="mt-1.5 w-full rounded border border-maia-border bg-maia-surface px-2 py-1 text-[12px] outline-none focus:border-maia-accent/40 placeholder:text-maia-text-muted disabled:opacity-60"
                    />
                  )}
                </div>
              )
            })}
          </div>
          <div className="flex justify-between items-center gap-3 mt-3">
            <button
              type="button"
              onClick={() => void restartClarify()}
              disabled={isGenerating || isClarifying}
              title="清空已确认的问答，从第 1 轮重新澄清"
              className="text-[12px] text-maia-text-muted hover:text-maia-text disabled:opacity-40"
            >
              清空旧答案，重新澄清
            </button>
            <div className="flex items-center gap-3">
              <button
                type="button"
                onClick={() => void skipClarify()}
                disabled={isGenerating || isClarifying}
                className="text-[12px] text-maia-text-muted hover:text-maia-text disabled:opacity-40"
              >
                直接生成文档
              </button>
              <Button
                onClick={() => void confirmClarifyRound()}
                disabled={isGenerating || isClarifying}
              >
                {isClarifying
                  ? <><Loader2 className="h-3.5 w-3.5 animate-spin" />正在检查是否还有新问题…</>
                  : isLastRound
                    ? <>开始生成文档<ArrowRight className="h-3.5 w-3.5" /></>
                    : <>确认，继续检查<ArrowRight className="h-3.5 w-3.5" /></>}
              </Button>
            </div>
          </div>
          {isClarifying && (
            <div className="mt-2 flex items-center gap-2 text-[12px] text-maia-accent">
              <Loader2 className="h-3 w-3 animate-spin" />
              正在结合你的回答检查是否还有新问题…
              {clarifyHint && (
                <span className="text-maia-text-muted">{clarifyHint}</span>
              )}
              <button
                type="button"
                onClick={stopGeneration}
                className="ml-auto text-maia-danger hover:underline"
              >
                中止
              </button>
            </div>
          )}
        </div>
      )}

      {clarifyRounds.length === 0 && !clarifyFailed && (
        <>
          {/* 第 1 轮没有轮次卡片，阶段/进度提示单独一行，避免挤进按钮文案 */}
          {isClarifying && clarifyHint && (
            <div className="mt-3 text-right text-[12px] text-maia-text-muted">
              {clarifyHint}
            </div>
          )}
          <div className="flex justify-end items-center gap-2 mt-4">
            {isClarifying && (
              <button
                type="button"
                onClick={stopGeneration}
                className="text-[12px] text-maia-danger hover:underline"
              >
                中止
              </button>
            )}
            <Button onClick={generateSpec} disabled={!description.trim() || isGenerating || isClarifying}>
              {isClarifying
                ? <><Loader2 className="h-3.5 w-3.5 animate-spin" />正在判断需求是否完整…</>
                : isGenerating
                  ? <><Loader2 className="h-3.5 w-3.5 animate-spin" />生成中...</>
                  : <>生成 MD 文档<ArrowRight className="h-3.5 w-3.5" /></>}
            </Button>
          </div>
        </>
      )}
    </div>
  )
}

/**
 * 概览层容器：懒加载节点树。
 *
 * 默认折叠，因为解析（尤其带摘要时）需要请求后端；
 * 使用者需要看要点时再展开，避免每次进入 Step2 都产生开销。
 */
function OutlineSection({
  toolId, md, onApply,
}: {
  toolId: string
  md: string
  onApply: (updatedMd: string) => void
}) {
  const [open, setOpen] = useState(false)
  const [outline, setOutline] = useState<SpecOutline | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [summarizing, setSummarizing] = useState(false)
  const [summaryLoaded, setSummaryLoaded] = useState(false)
  const [table, setTable] = useState<SpecTable | null>(null)
  // 记录缓存对应的文档内容：文档被修改后旧节点树即失效，需重新解析
  const [cachedFor, setCachedFor] = useState('')

  // 文档变化时刷新节点树。
  //
  // 此前是「直接丢弃缓存 + 折叠面板」：改了任一单元格都会走
  // onApply → setGeneratedMd → md 变化 → 概览被清空收起。
  // 于是「改一个默认值」的观感是面板自己关掉，再点开还要重新解析，
  // 连续改几个参数就得反复开关。
  //
  // 结构解析与表格解析都是毫秒级纯文本处理（不调模型），所以这里
  // 改成就地重新解析：只在使用者已经加载过概览时刷新，保持展开状态，
  // 摘要（要调模型，按文档内容缓存）也无需清空重取。
  // 从未展开过概览的人不受影响，不产生任何额外请求。
  useEffect(() => {
    if (!outline || cachedFor === md) return
    let cancelled = false
    // 编辑文档时 md 每敲一键就变一次：立刻解析等于每次按键都打一组请求
    // （结构 + 表格），紧随其后的「自动带入摘要」还会调一次模型。
    // 等使用者停手 500ms 再刷新一次即可。
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const { toolApi } = await import('@/services/api/tool')
          const [res, tbl] = await Promise.all([
            toolApi.getSpecOutline(toolId, md, false),
            toolApi.getSpecTable(toolId, md).catch(() => ({
              has_table: false, header: [], rows: [], align: [],
            })),
          ])
          if (cancelled) return
          setOutline(res)
          setTable(tbl)
          setCachedFor(md)
          // 摘要是按旧文档内容生成的，不能沿用：本次刷新用的是
          // with_summary=false，节点里的摘要会是空的，这里同步把标记复位，
          // 让使用者按需重新生成（后端按内容哈希缓存，没改过的文档直接命中）。
          setSummaryLoaded(false)
        } catch {
          // 刷新失败就收起面板，比停在一份与当前文档不符的旧节点树上更安全
          if (!cancelled) { setOutline(null); setOpen(false) }
        }
      })()
    }, 500)
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [md, outline, cachedFor, toolId])

  // 默认只加载结构（约 1ms，秒开）。
  // 人话摘要需调用推理模型，实测 30 秒左右 —— 不能让它阻塞"查看概览"，
  // 因此改为使用者主动点击「生成通俗解读」时才请求。
  const load = async () => {
    if (outline && cachedFor === md) { setOpen(!open); return }
    setLoading(true); setError('')
    try {
      const { toolApi } = await import('@/services/api/tool')
      // 结构与表格都是纯解析（毫秒级），一起加载不影响秒开体验
      const [res, tbl] = await Promise.all([
        toolApi.getSpecOutline(toolId, md, false),
        // 无表格时回退到完整形状（has_table=false 使消费方跳过渲染），
        // 缺省字段给空数组，避免联合类型污染 setTable
        toolApi.getSpecTable(toolId, md).catch(() => ({
          has_table: false, header: [], rows: [], align: [],
        })),
      ])
      setOutline(res)
      setTable(tbl)
      setCachedFor(md)
      setOpen(true)
    } catch (e) {
      setError(String(e))
    } finally {
      setLoading(false)
    }
  }

  // 生成人话摘要。
  // generate-spec 已在后台预生成并缓存，因此这里通常命中缓存、秒回；
  // 只有缓存未就绪（如手动改了文档）才需要等待模型。
  const genSummaries = async () => {
    if (summaryLoaded || summarizing) return
    setSummarizing(true); setError('')
    try {
      const { toolApi } = await import('@/services/api/tool')
      const res = await toolApi.getSpecOutline(toolId, md, true)
      setOutline(res)
      setCachedFor(md)
      setSummaryLoaded(true)
      if (res.warning) setError(res.warning)
    } catch (e) {
      setError(String(e))
    } finally {
      setSummarizing(false)
    }
  }

  // 展开时若摘要已缓存（后台预生成完成），直接带入，无需用户再点一次
  useEffect(() => {
    if (!open || !outline || summaryLoaded || summarizing) return
    if (outline.cached) return   // 首次加载已带摘要
    void (async () => {
      try {
        const { toolApi } = await import('@/services/api/tool')
        const res = await toolApi.getSpecOutline(toolId, md, true)
        // 命中缓存才自动应用；否则等用户主动点按钮（避免无谓等待）
        if (res.cached) {
          setOutline(res); setCachedFor(md); setSummaryLoaded(true)
        }
      } catch { /* 忽略：用户可手动触发 */ }
    })()
  }, [open, outline, summaryLoaded, summarizing, toolId, md])

  return (
    <div className="mb-3 rounded-lg border border-maia-border">
      <button
        onClick={load}
        disabled={loading}
        className="w-full flex items-center justify-between px-3 py-2 text-left hover:bg-maia-bg/40"
      >
        <span className="flex items-center gap-1.5">
          <FileText className="h-3.5 w-3.5 text-maia-accent" />
          <span className="text-[13px] text-maia-text-secondary">
            文档要点概览
          </span>
          <span className="text-[12px] text-maia-text-muted">
            （看不懂技术文档时先看这里）
          </span>
        </span>
        <span className="flex items-center gap-1.5">
          {loading && <Loader2 className="h-3 w-3 animate-spin text-maia-text-muted" />}
          {open
            ? <ChevronDown className="h-3 w-3 text-maia-text-muted" />
            : <ChevronRight className="h-3 w-3 text-maia-text-muted" />}
        </span>
      </button>

      {open && outline && (
        <div className="px-3 pb-3">
          {outline.warning && (
            <div className="text-[12px] text-amber-500 mb-2">{outline.warning}</div>
          )}

          {/* 表格表单化编辑：改参数值这类确定性改动直接改，0 延迟、不调 LLM */}
          {table?.has_table && (
            <TableEditView
              toolId={toolId}
              table={table}
              md={md}
              /* 只把新文档交回上层，节点树/表格交给上面的 effect 就地刷新。
                 这里曾额外 setOutline(null)+setOpen(false)：改一个单元格
                 面板就自己收起，连续改几个参数要反复开关。 */
              onApplied={onApply}
            />
          )}

          {/* 人话摘要：慢操作，按需触发并显示等待预期，避免阻塞概览展开 */}
          <div className="mb-2 flex items-center gap-2">
            {summaryLoaded ? (
              <span className="text-[12px] text-maia-success">
                已生成通俗解读
              </span>
            ) : (
              <>
                <button
                  onClick={genSummaries}
                  disabled={summarizing}
                  className="flex items-center gap-1 text-[12px] px-2 py-0.5 rounded border border-maia-border text-maia-accent hover:bg-maia-accent/10 disabled:opacity-60"
                >
                  {summarizing
                    ? <Loader2 className="h-2.5 w-2.5 animate-spin" />
                    : <Sparkles className="h-2.5 w-2.5" />}
                  {summarizing ? '正在生成…' : '生成通俗解读'}
                </button>
                <span className="text-[12px] text-maia-text-muted">
                  {summarizing
                    ? '需调用模型逐段概括，约需 30 秒'
                    : '把每段技术描述翻译成大白话（文档未改动时会自动缓存）'}
                </span>
              </>
            )}
          </div>

          <SpecOutlineView
            outline={outline}
            toolId={toolId}
            md={md}
            /* 同上：应用精化结果后由 effect 就地刷新节点树，不再收起面板 */
            onApply={onApply}
          />
        </div>
      )}
      {error && (
        <div className="px-3 pb-2 text-[12px] text-maia-danger">{error}</div>
      )}
    </div>
  )
}

// ── 模型思考过程面板（reasoning 事件流式展示） ───────────────
function ReasoningPanel({ text, active }: { text: string; active: boolean }) {
  const ref = useRef<HTMLPreElement>(null)
  const [collapsed, setCollapsed] = useState(false)

  useEffect(() => {
    if (active) setCollapsed(false)
    else setCollapsed(true)
  }, [active])

  useEffect(() => {
    if (active && !collapsed && ref.current) ref.current.scrollTop = ref.current.scrollHeight
  }, [text, active, collapsed])

  if (!text && !active) return null

  return (
    <div className="mb-3 rounded-lg border border-maia-border bg-maia-bg/40">
      <button
        type="button"
        onClick={() => setCollapsed((c) => !c)}
        className="flex items-center gap-1.5 w-full px-3 py-1.5 text-[12px] text-maia-text-muted border-b border-maia-border hover:text-maia-text"
      >
        {active ? <Loader2 className="h-3 w-3 animate-spin text-maia-accent" /> : <span>🧠</span>}
        <span className="mr-auto">{active ? '模型思考中…' : `模型思考过程（${text.length} 字）`}</span>
        {active ? <span className="text-maia-text-muted/70">思考内容实时输出</span> : <span className="text-maia-accent">{collapsed ? '展开' : '收起'}</span>}
      </button>
      {!collapsed && (
        <pre
          ref={ref}
          className="px-3 py-2 max-h-[160px] overflow-auto text-[12px] font-mono whitespace-pre-wrap break-all text-maia-text-secondary leading-relaxed"
        >
          {text || '等待模型输出…'}
        </pre>
      )}
    </div>
  )
}

// ── 生成后的对话式纠偏面板 ──────────────────────────────────────
function SpecChatPanel() {
  const {
    specChatMessages, isRefiningSpec, refineProgress, specUndo,
    sendSpecChat, stopRefiningSpec, undoSpecChange, isGenerating,
  } = useToolEditorStore()
  const [open, setOpen] = useState(true)
  const [text, setText] = useState('')
  const endRef = useRef<HTMLDivElement>(null)
  useStickToBottom(endRef, specChatMessages.length + refineProgress.length)

  const busy = isRefiningSpec || isGenerating
  const submit = () => {
    const content = text.trim()
    if (!content || busy) return
    setText('')
    void sendSpecChat(content)
  }
  const toggle = () => setOpen((v) => !v)

  return (
    <div className="mb-3 rounded-lg border border-maia-border">
      <div className="flex items-center justify-between px-3 py-2 hover:bg-maia-bg/40">
        <button
          type="button"
          onClick={toggle}
          className="flex-1 flex items-center gap-1.5 text-left"
        >
          <Sparkles className="h-3.5 w-3.5 text-maia-accent" />
          <span className="text-[13px] text-maia-text-secondary">和 AI 对话修改文档</span>
          {isRefiningSpec && <Loader2 className="h-3 w-3 animate-spin text-maia-accent" />}
        </button>
        <div className="flex items-center gap-2">
          {specUndo.length > 0 && (
            <button
              type="button"
              onClick={undoSpecChange}
              title="恢复为上一次对话修改前的文档"
              className="text-[12px] text-maia-text-muted hover:text-maia-accent"
            >
              撤销本次修改
            </button>
          )}
          <button type="button" onClick={toggle}>
            {open
              ? <ChevronDown className="h-3 w-3 text-maia-text-muted" />
              : <ChevronRight className="h-3 w-3 text-maia-text-muted" />}
          </button>
        </div>
      </div>

      {open && (
        <div className="px-3 pb-3 border-t border-maia-border">
          <p className="text-[12px] text-maia-text-muted mt-2 mb-2">
            直接说要改哪里，例如「把输出改成表格，列为 时间/数值」「默认值统一改成 4」。
            修改会应用到上方文档，最终仍需点工具条上的「保存文档」落盘。
          </p>
          {specChatMessages.length > 0 && (
            <div className="max-h-56 overflow-auto space-y-2 mb-2 pr-1">
              {specChatMessages.map((m, i) => (
                <div
                  key={i}
                  className={`max-w-[85%] rounded-lg px-3 py-2 text-[12px] whitespace-pre-wrap ${
                    m.role === 'user'
                      ? 'ml-auto bg-maia-accent/10 text-maia-text'
                      : 'bg-maia-bg text-maia-text-secondary'
                  }`}
                >
                  {m.content}
                </div>
              ))}
              <div ref={endRef} />
            </div>
          )}
          {isRefiningSpec && (
            <div className="mb-2 flex items-center gap-1.5 text-[12px] text-maia-accent">
              <Loader2 className="h-3 w-3 animate-spin" />
              正在按你的要求更新文档…{refineProgress ? `（已接收 ${refineProgress} 字）` : ''}
              <button
                type="button"
                onClick={stopRefiningSpec}
                className="ml-auto text-maia-danger hover:underline"
              >
                中止
              </button>
            </div>
          )}
          <div className="flex items-end gap-2">
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                  e.preventDefault()
                  submit()
                }
              }}
              rows={2}
              disabled={busy}
              placeholder={isGenerating ? '文档生成完成后即可对话修改' : '描述要改哪里（Ctrl/Cmd+Enter 发送）'}
              className="flex-1 rounded-lg border border-maia-border bg-maia-surface px-3 py-2 text-[12px] outline-none resize-none focus:border-maia-accent/40 placeholder:text-maia-text-muted disabled:opacity-60"
            />
            <Button size="sm" onClick={submit} disabled={!text.trim() || busy}>
              发送
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}

function Step2() {
  const { generatedMd, setGeneratedMd, tags, addTag, removeTag, generateCode, stopGeneration, setStep, isGenerating, error,
          reasoningStream, genStatus, editingToolId, isRefiningSpec } = useToolEditorStore()
  const [editing, setEditing] = useState(false)
  const [newTag, setNewTag] = useState('')
  // Markdown 用 2 空格缩进
  const onTabIndent = useTabIndent('  ')
  const notifyEdit = useToolEditorStore((s) => s.notifyEdit)
  const mdRef = useRef<HTMLTextAreaElement>(null)

  // 流式输出时自动滚动到底部
  useEffect(() => {
    if (mdRef.current) mdRef.current.scrollTop = mdRef.current.scrollHeight
  }, [generatedMd])

  // 内容变更后标记「未保存」（仅对已注册工具生效）
  const handleMdChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setGeneratedMd(e.target.value)
    notifyEdit()
  }

  // 应用节点精化结果：写入编辑框并标记为「未保存」
  const handleMdApply = (updatedMd: string) => {
    setGeneratedMd(updatedMd)
    notifyEdit()
  }

  const handleAddTag = () => {
    const t = newTag.trim()
    if (t) { addTag(t); setNewTag(''); setEditing(false) }
  }

  // 生成中且尚无正文时，只显示思考面板，不显示空白编辑区
  const showEditor = !isGenerating || generatedMd.trim().length > 0

  return (
    <div className="max-w-3xl mx-auto">
      <h3 className="text-lg font-semibold text-maia-text-heading mb-2">Step 2: 审阅 &amp; 编辑 MD 规范文档</h3>
      {/* 编辑态的「正在编辑 xxx」提示与标题栏「编辑中：」重复，已去掉；
          编辑/新建统一用这句中性文案。 */}
      <p className="text-sm text-maia-text-secondary mb-3">
        在此编辑工具规范。执行配置请在上方修改，保存时自动写入文档头。
      </p>

      <ReasoningPanel text={reasoningStream} active={isGenerating && !genStatus} />

      {/* 文档流式结束后，后端还要非流式生成标签（10~30 秒）——
          明确告知阶段，避免看起来像卡死 */}
      {isGenerating && genStatus && (
        <div className="mb-3 flex items-center gap-1.5 text-[13px] text-maia-accent">
          <Loader2 className="h-3 w-3 animate-spin" />{genStatus}
        </div>
      )}

      {/* 标签 — 与 ToolDetailView 保持一致的内联风格 */}
      <div className="flex items-center gap-1 mb-3">
        <Tag className="h-3.5 w-3.5 text-amber-400 shrink-0" />
        {tags.map(tag => (
          <span key={tag} className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[12px] bg-maia-warning-bg text-maia-warning border border-maia-warning/30 font-medium">
            {tag}
            <button onClick={() => removeTag(tag)} className="hover:text-red-400"><X className="h-2.5 w-2.5" /></button>
          </span>
        ))}
        {editing ? (
          <form onSubmit={e => { e.preventDefault(); handleAddTag() }} className="inline-flex">
            <input
              value={newTag}
              onChange={e => setNewTag(e.target.value)}
              placeholder="+标签"
              className="w-16 h-5 px-1 rounded border border-amber-300 bg-maia-bg text-[12px] text-maia-text outline-none"
              autoFocus
              onBlur={() => { if (!newTag.trim()) setEditing(false) }}
            />
          </form>
        ) : (
          <button
            onClick={() => setEditing(true)}
            className="inline-flex items-center justify-center h-5 w-5 rounded border border-dashed border-maia-border text-maia-text-muted hover:text-amber-500 hover:border-amber-400"
            title="添加标签"
          >
            <Plus className="h-3 w-3" />
          </button>
        )}
      </div>

      {/* 生成后的对话式纠偏：比逐节点手动定位更适合「整体改」类需求 */}
      {generatedMd.trim() && <SpecChatPanel />}

      {/* 概览层：人话要点 + 节点级精化。
          放在技术文档上方，让使用者先建立整体印象，再决定是否深入细节。
          必须等文档生成完成后才挂载：生成中文档每个 token 都在变，一旦挂载
          就会按 md 反复重解析并自动调 with_summary=true，等于每 token 打一次
          模型。与上面的对话面板同时机可用（都以 isGenerating 为准）。
          新建工具（尚未注册）同样可用，此时用占位 id，精化不能落盘。 */}
      {!isGenerating && generatedMd.trim() && (
        <OutlineSection
          toolId={editingToolId || DRAFT_TOOL_ID}
          md={generatedMd}
          onApply={handleMdApply}
        />
      )}

      {showEditor && (
        <textarea
          ref={mdRef}
          data-testid="tool-editor-md"
          value={generatedMd}
          onChange={handleMdChange}
          onKeyDown={onTabIndent}
          rows={18}
          readOnly={isGenerating || isRefiningSpec}
          className="w-full rounded-lg border border-maia-border bg-maia-bg/50 px-4 py-3 text-[13px] font-mono outline-none resize-y focus:border-maia-accent/40"
          spellCheck={false}
        />
      )}

      {/* 生成代码的流式预览已移至 Step3（点击「生成代码」即刻切换，
          代码在第 3 步核验页内长出），此处不再需要 */}

      {error && <div className="flex items-center gap-1.5 mt-2 text-[13px] text-maia-danger"><XCircle className="h-3 w-3" />{error}</div>}
      <div className="flex justify-between mt-4">
        <Button variant="outline" onClick={() => setStep(1)} disabled={isGenerating || isRefiningSpec}><ArrowLeft className="h-3.5 w-3.5" />返回修改需求</Button>
        <div className="flex items-center gap-2">
          {isGenerating ? (
            <Button variant="outline" onClick={stopGeneration}>
              <XCircle className="h-3.5 w-3.5" />中止生成
            </Button>
          ) : (
            <Button onClick={generateCode} disabled={!generatedMd.trim() || isRefiningSpec}>
              生成代码和测试<ArrowRight className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
      </div>
    </div>
  )
}

function Step3({ contract }: { contract: ResourceContract | null }) {
  const [selectedEntry, setEntry] = useState('')
  const [portValues, setPortValues] = useState<Record<string,string>>({})
  const [inputError, setInputError] = useState('')
  const entries = contract?.protocol_mode === 'ports' ? contract.entries : undefined
  const entry = entries?.[selectedEntry] ? selectedEntry : Object.keys(entries ?? {})[0]
  const fields = entries?.[entry]?.fields ?? {}
  const values = { ...initialValues(fields), ...portValues }
  const { generatedCode, params, modes, selectedMode, setSelectedMode, testInputs, testOutput, registerTool, runTest, stopTest, autoDebug, stopAutoDebug,
          setStep, isGenerating, isTesting, isAutoDebugging, error, debugRounds, debugStream, setTestInput,
          setGeneratedCode, baselineCode, stopGeneration, reasoningStream, governanceDirty, editingToolId,
          governance, setGovernance } = useToolEditorStore()
  const systemLimit = useResourceStore(s => s.debugMaxRounds)
  const gateway = useResourceStore(s => s.toolResources.find(t => t.id === editingToolId)?.deploymentRequiresGateway)
  const restricted = requiresGateway(governance, gateway)
  const pendingConfig = Boolean(editingToolId && governanceDirty)
  const logEndRef = useRef<HTMLDivElement>(null)
  const fileInputRefs = useRef<Map<string, HTMLInputElement>>(new Map())
  // 导师分支的行号/可编辑代码 ref 已随代码区统一为"手工微调切换 + Highlight 预览"而移除
  const [uploadedFiles, setUploadedFiles] = useState<Map<string, File>>(new Map())
  // 面板高度（px），初始值
  const [codeHeight] = useState(300)
  const [logHeight, setLogHeight] = useState(180)
  const containerRef = useRef<HTMLDivElement>(null)
  // 数据空间文件选择器状态
  const [filePickerOpen, setFilePickerOpen] = useState(false)
  const [filePickerParam, setFilePickerParam] = useState<string>('')
  // 代码手工微调开关。编辑已有工具时默认就进编辑态：跳到第 3 步
  // 的目的几乎总是「改代码」，不该再多点一次「手工微调」。
  const [isEditingCode, setIsEditingCode] = useState(
    () => Boolean(useToolEditorStore.getState().editingToolId))

  const codeDirty = generatedCode.trim() !== baselineCode.trim()
  // Python 代码用 4 空格缩进
  const onCodeTabIndent = useTabIndent('    ')
  const notifyEdit = useToolEditorStore((s) => s.notifyEdit)
  // 代码区滚动跟随（预览 div 与编辑 textarea 二选一渲染，ref 共用）
  const codeBoxRef = useRef<HTMLDivElement | HTMLTextAreaElement | null>(null)
  useStickToBottom(codeBoxRef, generatedCode)
  // 代码变更后触发防抖自动保存
  const handleCodeEdit = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setGeneratedCode(e.target.value)
    notifyEdit()
  }

  // 自动调试日志随流式事件增长时贴底跟随（含 debugStream 增量输出）；
  // 上翻翻看历史时不打扰，滚回底部后自动恢复跟随。
  // 依赖用内容总长度：store 是原地修改 round 元素，仅数组长度不变时
  // （如 analysis 逐 token 追加）无法触发跟随。
  const debugLogSize = debugStream.length + debugRounds.reduce(
    (n, r) => n + (r.stdout?.length || 0) + (r.stderr?.length || 0)
      + (r.analysis?.length || 0) + (r.code?.length || 0), 0)
  useStickToBottom(logEndRef, debugLogSize)

  const handleFileUpload = (paramName: string, e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (file) {
      const next = new Map(uploadedFiles); next.set(paramName, file)
      setUploadedFiles(next)
      setTestInput(paramName, file.name)
    }
  }

  const handleRunTest = () => {
    const files = uploadedFiles.size > 0 ? Array.from(uploadedFiles.values()) : undefined
    if (entries) {
      try {
        setInputError('')
        void runTest(undefined, entry, readFields(fields, values))
      } catch (err) { setInputError(String(err)) }
    } else void runTest(files)
  }

  const handleAutoDebug = () => {
    const files = uploadedFiles.size > 0 ? Array.from(uploadedFiles.values()) : undefined
    autoDebug(files)
  }

  const isPathParam = (name: string, type: string) =>
    type.toLowerCase().includes('path') || name.toLowerCase().includes('path') || name.toLowerCase().includes('file')

  const handleLogResize = useCallback((delta: number) => {
    setLogHeight(h => Math.max(80, Math.min(500, h - delta)))
  }, [])

  return (
    <div className="max-w-5xl mx-auto h-full min-h-0 flex flex-col" ref={containerRef}>
      <div className="flex items-center justify-between mb-2 shrink-0">
        <h3 className="text-lg font-semibold text-maia-text-heading">Step 3: 代码预览 &amp; 沙箱测试</h3>
      </div>

      {/* 点击「生成代码」后即刻进入本步：先显示模型思考流，代码开始输出后
          在下方代码区流式长出——与 AgentEditor 的行为保持一致 */}
      {isGenerating && (
        <div className="mb-2 shrink-0">
          <ReasoningPanel text={reasoningStream} active={!generatedCode.trim()} />
          <button
            onClick={stopGeneration}
            className="flex items-center gap-1 text-[12px] text-maia-danger hover:underline"
          >
            <XCircle className="h-3 w-3" />中止生成，返回文档
          </button>
        </div>
      )}

      {/* 上半部分：代码 + 测试区（水平分割） */}
      <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
        <div className="grid grid-cols-5 gap-4 flex-1 min-h-0">
          {/* 左：代码预览 / 手工微调 */}
          <div className="col-span-3 flex flex-col min-h-0">
            <div className="flex items-center justify-between mb-2 shrink-0">
              <div className="flex items-center gap-1.5">
                <FileCode className="h-3.5 w-3.5 text-amber-400" />
                <span className="text-[13px] font-medium text-maia-text-secondary">
                  {isGenerating ? '正在生成代码…' : '生成代码'}
                </span>
                {isGenerating && <Loader2 className="h-3 w-3 animate-spin text-maia-accent" />}
                {codeDirty && <span className="text-[12px] text-amber-500">已手工修改</span>}
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  onClick={() => setIsEditingCode(!isEditingCode)}
                  className="flex items-center gap-1 text-[12px] text-maia-text-muted hover:text-maia-accent px-1.5 py-0.5 rounded border border-maia-border"
                >
                  {isEditingCode ? '预览' : '手工微调'}
                </button>
                {/* 保存代码 / 同步代码改动到文档 已上移到步骤工具条右侧 */}
              </div>
            </div>
            {isEditingCode ? (
              <textarea
                ref={codeBoxRef as React.RefObject<HTMLTextAreaElement>}
                value={generatedCode}
                onChange={handleCodeEdit}
                onKeyDown={onCodeTabIndent}
                spellCheck={false}
                className="flex-1 min-h-0 rounded-lg border border-maia-border bg-maia-code-bg text-maia-code-text px-3 py-2 text-[13px] font-mono leading-[22px] outline-none resize-none focus:border-maia-accent/40"
                style={{ maxHeight: codeHeight }}
              />
            ) : (
            <div ref={codeBoxRef as React.RefObject<HTMLDivElement>} className="flex-1 min-h-0 rounded-lg border border-maia-border bg-maia-code-bg overflow-auto" style={{ maxHeight: codeHeight }}>
              <Highlight theme={themes.vsDark} code={generatedCode || '# 等待生成代码...'} language="python">
                {({ style, tokens, getLineProps, getTokenProps }) => (
                  <pre style={style} className="px-3 py-2 text-[13px] font-mono leading-[22px] m-0">
                    {tokens.map((line, i) => (
                      <div key={i} {...getLineProps({ line })}>
                        <span className="inline-block w-8 text-right mr-3 text-white/20 select-none text-[12px]">{i + 1}</span>
                        {line.map((token, key) => (
                          <span key={key} {...getTokenProps({ token })} />
                        ))}
                      </div>
                    ))}
                  </pre>
                )}
              </Highlight>
            </div>
            )}
          </div>

          {/* 右：沙箱测试 */}
          <div className="col-span-2 flex flex-col min-h-0" style={{ maxHeight: codeHeight }}>
            <div className="flex items-center gap-1.5 mb-2 shrink-0">
              <Play className="h-3.5 w-3.5 text-amber-400" />
              <span className="text-[13px] font-medium text-maia-text-secondary">沙箱测试</span>
            </div>
            <div className="flex-1 min-h-0 overflow-auto">
              {/* 模式选择（多模式工具） */}
              {entries && <div className="space-y-2 mb-3 text-xs">
                <label>入口端口
                  <select className="block w-full border border-maia-border bg-maia-surface p-1" value={entry}
                    onChange={e => { setEntry(e.target.value); setPortValues({}); setInputError('') }}>
                    {Object.keys(entries).map(key => <option key={key}>{key}</option>)}
                  </select>
                </label>
                <InputFields fields={fields} values={values} change={setPortValues} />
                {inputError && <p className="text-maia-danger">{inputError}</p>}
              </div>}
              {!entries && modes.length > 0 && (
                <div className="mb-2">
                  <div className="text-[12px] text-maia-text-muted uppercase font-semibold mb-1">模式</div>
                  <div className="relative">
                    <select
                      value={selectedMode}
                      onChange={(e) => setSelectedMode(e.target.value)}
                      className="h-7 w-full appearance-none rounded border border-maia-border bg-maia-surface px-2 pr-8 text-[12px] text-maia-text focus:outline-none focus:border-maia-accent cursor-pointer"
                    >
                      {modes.map((m) => (
                        <option key={m.id} value={m.id}>{m.name}{m.desc ? ` - ${m.desc}` : ''}</option>
                      ))}
                    </select>
                    <span className="absolute right-2 top-1/2 -translate-y-1/2 pointer-events-none text-maia-text-muted text-[13px]">▾</span>
                  </div>
                </div>
              )}

              {/* 测试输入表单 */}
              {!entries && params.length > 0 && (
                <div className="mb-2 space-y-2">
                  <div className="text-[12px] text-maia-text-muted uppercase font-semibold">测试参数</div>
                  {params.filter((p) => !selectedMode || !p.mode || p.mode === selectedMode).map((p) => (
                    <div key={p.name}>
                      <div className="text-[12px] text-maia-text-muted mb-0.5 flex items-center gap-1">
                        {p.name} <span className="text-maia-accent/60">({p.type})</span>
                        {p.required && <span className="text-maia-danger">*</span>}
                      </div>
                      {isPathParam(p.name, p.type) ? (
                        <div className="flex gap-1">
                          <input type="text" value={testInputs[p.name] || ''}
                            onChange={e => setTestInput(p.name, e.target.value)}
                            className="flex-1 h-7 rounded border border-maia-border px-2 text-[13px] font-mono leading-[22px] outline-none focus:border-maia-accent"
                            placeholder={p.desc || p.name} />
                          <button
                            onClick={() => { setFilePickerParam(p.name); setFilePickerOpen(true) }}
                            className="shrink-0 h-7 px-2 text-[12px] rounded border border-maia-border hover:bg-maia-sidebar-hover text-maia-text-secondary"
                            title="从数据空间选择文件"
                          ><Database className="h-3 w-3 inline" /> 选择</button>
                          <button
                            onClick={() => fileInputRefs.current.get(p.name)?.click()}
                            className="shrink-0 h-7 px-2 text-[12px] rounded border border-maia-border hover:bg-maia-sidebar-hover text-maia-text-secondary"
                            title="上传本地文件"
                          >📎 上传</button>
                          <input type="file" ref={el => { if (el) fileInputRefs.current.set(p.name, el) }}
                            onChange={e => handleFileUpload(p.name, e)} className="hidden" />
                        </div>
                      ) : (
                        <input type="text" value={testInputs[p.name] || ''}
                          onChange={e => setTestInput(p.name, e.target.value)}
                          className="w-full h-7 rounded border border-maia-border px-2 text-[13px] font-mono leading-[22px] outline-none focus:border-maia-accent"
                          placeholder={p.desc || p.name} />
                      )}
                    </div>
                  ))}
                </div>
              )}

              {/* 测试输出 */}
              {testOutput && (
                <Card className="border-maia-border mt-2">
                  <CardBody>
                    <div className="text-[12px] text-maia-text-muted uppercase font-semibold mb-1">执行输出</div>
                    <pre className={`text-[13px] font-mono leading-[22px] max-h-[120px] overflow-auto whitespace-pre-wrap ${testOutput.success ? 'text-maia-success' : 'text-maia-danger'}`}>
                      {testOutput.stdout || '(空)'}
                    </pre>
                    {testOutput.stderr && (
                      <>
                        <div className="text-[12px] text-maia-warning uppercase font-semibold mt-1.5 mb-0.5">stderr</div>
                        <pre className="text-[12px] font-mono text-maia-danger leading-relaxed max-h-[80px] overflow-auto whitespace-pre-wrap">{testOutput.stderr}</pre>
                      </>
                    )}
                  </CardBody>
                </Card>
              )}

              {!testOutput && !isTesting && !isAutoDebugging && <div className="text-[12px] text-maia-text-muted mt-2">填写测试参数后运行</div>}
              {isTesting && <div className="flex items-center gap-1.5 mt-2 text-[13px] text-maia-accent"><Loader2 className="h-3 w-3 animate-spin" />测试中...</div>}

              <fieldset disabled={isTesting || isAutoDebugging}>
                <DebugSettings blocked={restricted} value={governance} onChange={setGovernance} systemLimit={systemLimit} pending={pendingConfig} />
              </fieldset>
              {/* 按钮 */}
              <div className="flex gap-1.5 mt-2">
                {isTesting ? (
                  <Button variant="danger" size="sm" className="flex-1" onClick={stopTest}><XCircle className="h-3.5 w-3.5" /> 停止测试</Button>
                ) : (
                  <Button variant="outline" size="sm" className="flex-1" onClick={handleRunTest} disabled={isTesting || isAutoDebugging || restricted}>
                    <Play className="h-3.5 w-3.5" /> 运行测试
                  </Button>
                )}
                {isAutoDebugging ? (
                  <Button variant="danger" size="sm" onClick={stopAutoDebug}><XCircle className="h-3.5 w-3.5" /> 停止调试</Button>
                ) : (
                  <Button size="sm" onClick={handleAutoDebug} disabled={isTesting || isAutoDebugging || pendingConfig || restricted}
                    title={pendingConfig ? '请先保存执行配置' : undefined}
                    className="bg-amber-600 hover:bg-amber-700"><Rocket className="h-3.5 w-3.5" /> 自动调试
                  </Button>
                )}
              </div>
            </div>
          </div>
        </div>

        {/* 可拖拽分隔线 — 代码/测试区 ↔ 调试日志 */}
        {(isAutoDebugging || debugRounds.length > 0) && (
          <ResizeHandle onResize={handleLogResize} />
        )}

        {/* 下半部分：自动调试日志 */}
        {(isAutoDebugging || debugRounds.length > 0) && (
          <div ref={logEndRef} className="shrink-0 rounded-lg border border-maia-border bg-maia-bg/50 overflow-auto" style={{ height: logHeight }}>
            <div className="px-3 py-2 text-[12px] font-semibold text-maia-text-secondary border-b border-maia-border sticky top-0 bg-maia-bg/90 z-10">
              🧠 自动调试日志 {isAutoDebugging && <Loader2 className="h-3 w-3 animate-spin inline ml-1" />}
            </div>
            <div className="p-2 space-y-1.5 font-mono text-[12px] text-maia-text-secondary">
              {debugStream && (
                <pre className="whitespace-pre-wrap break-all leading-relaxed text-[12px]">{debugStream}</pre>
              )}
              {debugRounds.map((round, i) => (
                <div key={i}>
                  <div className="flex items-center gap-2 text-[12px]">
                    <span className="text-maia-text-muted shrink-0">[第{round.round}轮]</span>
                    <span className={round.success ? 'text-maia-success' : 'text-maia-danger'}>
                      {round.success ? '通过' : '失败'}
                    </span>
                    {round.stdout && (
                      <span className="text-maia-text-secondary truncate max-w-[200px]">{round.stdout.slice(0, 80)}</span>
                    )}
                  </div>
                  {round.analysis && (
                    <pre className="text-maia-success font-mono text-[12px] whitespace-pre-wrap break-all ml-14 mt-0.5 leading-relaxed">{round.analysis}</pre>
                  )}
                  {round.code && (
                    <details className="ml-14 mt-1">
                      <summary className="cursor-pointer text-[12px] text-blue-400 hover:text-blue-300 select-none">
                        查看修改后的代码（{round.code.length} 字符）
                      </summary>
                      <pre className="text-maia-text-secondary font-mono text-[12px] whitespace-pre-wrap break-all mt-1 leading-relaxed border-l-2 border-blue-500/40 pl-2 max-h-[300px] overflow-auto">{round.code}</pre>
                    </details>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {error && <div className="flex items-center gap-1.5 mt-2 text-[13px] text-maia-danger shrink-0"><XCircle className="h-3 w-3" />{error}</div>}

      <div className="flex justify-between mt-3 pt-3 border-t border-maia-border shrink-0">
        <Button variant="outline" onClick={() => setStep(2)} disabled={isAutoDebugging}><ArrowLeft className="h-3.5 w-3.5" />返回修改 MD</Button>
        <div className="flex gap-2">
          <Button variant="danger" onClick={() => setStep(1)} disabled={isAutoDebugging}><XCircle className="h-3.5 w-3.5" />拒绝</Button>
          <Button onClick={registerTool} disabled={isGenerating || isAutoDebugging}>
            {isGenerating ? <><Loader2 className="h-3.5 w-3.5 animate-spin" />注册中...</> : <><CheckCircle2 className="h-3.5 w-3.5" />批准并注册发布</>}
          </Button>
        </div>
      </div>

      {/* 数据空间文件选择弹窗 */}
      {filePickerOpen && (
        <DataFilePicker
          paramName={filePickerParam}
          onSelect={(fullPath) => {
            setTestInput(filePickerParam, fullPath)
            setFilePickerOpen(false)
          }}
          onClose={() => setFilePickerOpen(false)}
        />
      )}
    </div>
  )
}

function Step4() {
  const { registeredId, reset } = useToolEditorStore()
  const setActiveView = useUIStore((s) => s.setActiveView)
  const selectedResource = useResourceStore((s) => s.selectedResource)
  // 注册完成后回到该工具详情页，让使用者立刻看到发布结果。
  // 仅当左侧选中的正是刚注册的工具时才跳转，否则会跳到别的工具详情页。
  const handleBack = () => {
    const cur = selectedResource as { type?: string; id?: string } | null
    const backTo = cur?.type === 'tool' && cur.id === registeredId ? 'tool-detail' : 'chat'
    setActiveView(backTo)
    reset()
  }
  return (
    <div className="max-w-md mx-auto text-center py-12">
      <div className="flex justify-center mb-4"><div className="flex items-center justify-center h-16 w-16 rounded-full bg-maia-success/10"><Rocket className="h-8 w-8 text-maia-success" /></div></div>
      <h3 className="text-lg font-semibold text-maia-text-heading mb-2">工具已发布！</h3>
      <Card className="border-maia-border mt-4"><CardBody><div className="space-y-2 text-left"><div className="flex justify-between text-[13px]"><span className="text-maia-text-muted">Tool ID</span><span className="font-mono text-maia-text">{registeredId}</span></div><div className="flex justify-between text-[13px]"><span className="text-maia-text-muted">状态</span><Badge variant="success">已注册</Badge></div></div></CardBody></Card>
      <div className="flex gap-3 justify-center mt-6">
        <Button variant="outline" onClick={handleBack}>
          {selectedResource?.type === 'tool' && (selectedResource as { id?: string }).id === registeredId
            ? '返回工具详情'
            : '返回对话'}
        </Button>
        <Button onClick={() => reset()}><Wrench className="h-3.5 w-3.5" />创建新工具</Button>
      </div>
    </div>
  )
}
