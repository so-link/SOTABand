import { useRef, useState, useEffect } from 'react'
import { ArrowRight, ArrowLeft, CheckCircle2, XCircle, Loader2, Rocket, Database, File, Upload, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardBody } from '@/components/ui/card'
import { useUIStore } from '@/stores/ui-store'
import { useDatasetEditorStore } from '@/stores/dataset-editor-store'

export function DatasetEditorView() {
  const store = useDatasetEditorStore()
  const setActiveView = useUIStore((s) => s.setActiveView)

  return (
    <div className="flex flex-col h-full bg-maia-surface">
      <div className="flex items-center justify-between px-4 py-2 border-b border-maia-border bg-maia-bg/50 shrink-0">
        <div className="flex items-center gap-2">
          <Database className="h-4 w-4 text-blue-500" />
          <span className="text-sm font-semibold text-maia-text-heading">数据集编辑器</span>
        </div>
        <button onClick={() => { store.reset(); setActiveView('chat') }} className="text-maia-text-muted hover:text-maia-text text-sm">× 关闭</button>
      </div>

      <div className="flex items-center gap-0 px-4 py-2 border-b border-maia-border bg-maia-surface shrink-0">
        {[1, 2, 3].map((s, i) => (
          <div key={s} className="flex items-center gap-0">
            <div className={`flex items-center gap-1.5 text-[12px] font-medium px-2 py-1 rounded-full ${
              store.step === s ? 'bg-maia-accent text-white' : store.step > s ? 'bg-maia-success/10 text-maia-success' : 'text-maia-text-muted'
            }`}>
              {store.step > s ? <CheckCircle2 className="h-3 w-3" /> : <span className="text-[12px]">{s}</span>}
              {['上传', '审阅', '注册'][i]}
            </div>
            {i < 2 && <div className="w-6 h-[1px] bg-maia-border mx-1" />}
          </div>
        ))}
      </div>

      <div className="flex-1 min-h-0 overflow-auto p-4">
        {store.step === 1 && <Step1 />}
        {store.step === 2 && <Step2 />}
        {store.step === 3 && <Step3 />}
      </div>
    </div>
  )
}

function Step1() {
  const { files, description, setDescription, uploadFile, removeFile, setFileDescription, generateSpec, isGenerating, error } = useDatasetEditorStore()
  const fileInputRef = useRef<HTMLInputElement>(null)
  const dirInputRef = useRef<HTMLInputElement>(null)

  // <input type="file"> 的「选文件」和「选文件夹」互斥：
  // 一旦带上 webkitdirectory，对话框就只能选目录、选不了单个文件。
  // 所以用两个隐藏 input 共用一个上传区，而不是要求用户理解两种模式。
  // webkitdirectory 在 @types/react 里没有声明，只能在 ref 上赋值。
  useEffect(() => {
    if (dirInputRef.current) dirInputRef.current.webkitdirectory = true
  }, [])

  const handleUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const fileList = e.target.files
    if (!fileList?.length) return
    for (const f of Array.from(fileList)) {
      await uploadFile(f)
    }
    e.target.value = ''
  }

  const handleDirUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const fileList = e.target.files
    if (!fileList?.length) return
    // webkitRelativePath 形如 mydata/images/a.jpg，首段是用户选中的文件夹名。
    // 保留首段：分两次上传两个文件夹时不会互相覆盖。
    for (const f of Array.from(fileList)) {
      await uploadFile(f, f.webkitRelativePath || f.name)
    }
    e.target.value = ''
  }

  return (
    <div className="max-w-2xl mx-auto">
      <h3 className="text-lg font-semibold text-maia-text-heading mb-2">Step 1: 上传文件 & 描述数据集</h3>

      {/* Upload area：一个区域，两种选法。两个隐藏 input 是因为浏览器不允许
          同一个选择器既选文件又选文件夹 */}
      <input ref={fileInputRef} type="file" multiple className="hidden" onChange={handleUpload} />
      <input ref={dirInputRef} type="file" multiple className="hidden" onChange={handleDirUpload} />
      <div
        onClick={() => fileInputRef.current?.click()}
        className="border-2 border-dashed border-maia-border rounded-lg p-6 text-center cursor-pointer hover:border-maia-accent/40 hover:bg-maia-accent-light/20 transition-colors mb-4"
      >
        <Upload className="h-6 w-6 text-maia-text-muted mx-auto mb-1" />
        <p className="text-sm text-maia-text-secondary">点击选择文件（支持多选）</p>
        <p className="text-[12px] text-maia-text-muted mt-1">图片、表格、文本、EDF 等格式</p>
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            dirInputRef.current?.click()
          }}
          className="mt-2 text-[12px] text-maia-accent hover:underline"
        >
          或者选择整个文件夹（保留目录结构）
        </button>
      </div>

      {/* Uploaded files with descriptions */}
      {files.length > 0 && (
        <div className="mb-4 space-y-2">
          <div className="flex items-center gap-1.5 text-[13px] font-medium text-maia-text-secondary"><File className="h-3 w-3" />已上传 {files.length} 个文件</div>
          {files.map(f => (
            <Card key={f.id} className="border-maia-border">
              <CardBody>
                <div className="flex items-start gap-3">
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-1.5 mb-1">
                      {/* 上传文件夹时同名文件会来自不同子目录，用相对路径做悬停提示 */}
                      <span
                        className="text-[13px] font-medium text-maia-text truncate"
                        title={f.relPath || f.fileName}
                      >
                        {f.fileName}
                      </span>
                      <Badge variant="default" className="text-[11px]">{f.format.toUpperCase()}</Badge>
                      <span className="text-[12px] text-maia-text-muted">{f.fileSize > 1024 ? `${(f.fileSize / 1024).toFixed(0)}KB` : `${f.fileSize}B`}</span>
                    </div>
                    <input
                      type="text"
                      value={f.description}
                      onChange={(e) => setFileDescription(f.id, e.target.value)}
                      placeholder="描述此文件的内容（如: 64通道EEG静息态数据，5分钟时长）"
                      className="w-full text-[12px] border border-maia-border rounded px-2 py-1 outline-none focus:border-maia-accent/40"
                    />
                  </div>
                  <button onClick={() => removeFile(f.id)} className="text-maia-text-muted hover:text-maia-danger shrink-0 mt-1"><X className="h-3.5 w-3.5" /></button>
                </div>
              </CardBody>
            </Card>
          ))}
        </div>
      )}

      {/* Overall description */}
      <div className="mb-4">
        <label className="text-[13px] font-medium text-maia-text-secondary block mb-1">数据集整体描述</label>
        <textarea
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="描述这个数据集的整体情况、用途和背景（如: '64通道EEG脑电数据，采样率256Hz，包含静息态和视觉刺激态两段记录，适用于脑电信号分析研究'）"
          rows={3}
          className="w-full rounded-lg border border-maia-border bg-maia-surface px-3 py-2 text-[13px] outline-none resize-none"
        />
      </div>

      {error && <div className="flex items-center gap-1.5 mt-2 text-[13px] text-maia-danger"><XCircle className="h-3 w-3" />{error}</div>}

      <div className="flex justify-end mt-4">
        <Button onClick={generateSpec} disabled={(!description.trim() && files.length === 0) || isGenerating}>
          {isGenerating ? <><Loader2 className="h-3.5 w-3.5 animate-spin" />生成中...</> : <>生成 MD 文档<ArrowRight className="h-3.5 w-3.5" /></>}
        </Button>
      </div>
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

function Step2() {
  const { generatedMd, setGeneratedMd, register, setStep, isGenerating, error,
          reasoningStream, stopGeneration } = useDatasetEditorStore()
  const mdRef = useRef<HTMLTextAreaElement>(null)

  // 流式输出时自动滚动到底部
  useEffect(() => {
    if (mdRef.current) mdRef.current.scrollTop = mdRef.current.scrollHeight
  }, [generatedMd])

  // 生成中且尚无正文时，只显示思考面板，不显示空白编辑区
  const showEditor = !isGenerating || generatedMd.trim().length > 0

  return (
    <div className="max-w-3xl mx-auto">
      <h3 className="text-lg font-semibold text-maia-text-heading mb-2">Step 2: 审阅 MD 规范文档</h3>

      <ReasoningPanel text={reasoningStream} active={isGenerating} />

      {showEditor && (
        <textarea
          ref={mdRef}
          value={generatedMd}
          onChange={(e) => setGeneratedMd(e.target.value)}
          rows={18}
          readOnly={isGenerating}
          className="w-full rounded-lg border border-maia-border bg-maia-bg/50 px-4 py-3 text-[13px] font-mono outline-none resize-y"
          spellCheck={false}
        />
      )}

      {error && <div className="flex items-center gap-1.5 mt-2 text-[13px] text-maia-danger"><XCircle className="h-3 w-3" />{error}</div>}
      <div className="flex justify-between mt-4">
        <Button variant="outline" onClick={() => setStep(1)} disabled={isGenerating}><ArrowLeft className="h-3.5 w-3.5" />返回</Button>
        {isGenerating ? (
          <Button variant="outline" onClick={stopGeneration}>
            <XCircle className="h-3.5 w-3.5" />中止生成
          </Button>
        ) : (
          <Button onClick={register} disabled={!generatedMd.trim()}>
            注册数据集<ArrowRight className="h-3.5 w-3.5" />
          </Button>
        )}
      </div>
    </div>
  )
}

function Step3() {
  const { registeredId, reset } = useDatasetEditorStore()
  const setActiveView = useUIStore((s) => s.setActiveView)
  return (
    <div className="max-w-md mx-auto text-center py-12">
      <div className="flex justify-center mb-4"><div className="flex items-center justify-center h-16 w-16 rounded-full bg-maia-success/10"><Rocket className="h-8 w-8 text-maia-success" /></div></div>
      <h3 className="text-lg font-semibold text-maia-text-heading mb-2">数据集已注册！</h3>
      <Card className="border-maia-border mt-4"><CardBody><div className="space-y-2 text-left"><div className="flex justify-between text-[13px]"><span className="text-maia-text-muted">Dataset ID</span><span className="font-mono text-maia-text">{registeredId}</span></div><div className="flex justify-between text-[13px]"><span className="text-maia-text-muted">状态</span><Badge variant="success">已注册</Badge></div></div></CardBody></Card>
      <div className="flex gap-3 justify-center mt-6">
        <Button variant="outline" onClick={() => { reset(); setActiveView('chat') }}>返回对话</Button>
        <Button onClick={() => reset()}>创建新数据集</Button>
      </div>
    </div>
  )
}
