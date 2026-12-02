import { useEffect, useState } from 'react'
import { ArrowLeft, ChevronLeft, ChevronRight, Download, ExternalLink, Globe, Package, Search } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardBody } from '@/components/ui/card'
import { marketApi, type MarketCatalog, type MarketTool } from '@/services/api/market'
import { formatFileSize } from '@/stores/dataset-repository-store'

export function OnlineMarketView() {
  const [input, setInput] = useState('')
  const [query, setQuery] = useState('')
  const [page, setPage] = useState(1)
  const [selected, setSelected] = useState('')
  const [catalog, setCatalog] = useState<MarketCatalog | null>(null)
  const [tool, setTool] = useState<MarketTool | null>(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)

  useEffect(() => {
    // 切换搜索、页码或工具后，上一请求可能更晚返回，撤销它以免覆盖当前页面。
    const controller = new AbortController()
    const signal = controller.signal
    async function load() {
      setBusy(true)
      setError('')
      try {
        if (selected) {
          const detail = await marketApi.detail(selected, signal)
          if (!signal.aborted) setTool(detail)
        } else {
          const result = await marketApi.list(query, page, signal)
          if (signal.aborted) return
          // 查看详情期间工具可能被下架。若当前页已消失，保留搜索条件，
          // 切到最新的末页重新取数；空库时回到第 1 页，继续显示正确的空态。
          const lastPage = Math.max(1, result.pages)
          if (page > lastPage) {
            setPage(lastPage)
            return
          }
          setCatalog(result)
        }
      } catch (cause) {
        if (!signal.aborted) setError(cause instanceof Error ? cause.message : '读取在线工具库失败')
      }
      // 越界时由新页的请求结束加载，避免在两次请求之间闪现旧列表或空态。
      if (!signal.aborted) setBusy(false)
    }
    void load()
    return () => controller.abort()
  }, [query, page, selected, retry])

  return (
    <div className="flex flex-col h-full bg-maia-surface overflow-auto text-[13px] text-maia-text">
      <header className="flex items-center gap-2 px-4 py-2 border-b border-maia-border bg-maia-bg/50">
        <Globe size={16} className="text-maia-accent" />
        <h2 className="font-semibold text-maia-text-heading">在线工具库</h2>
        {catalog && <a className="ml-auto inline-flex items-center gap-1 text-maia-text-secondary hover:text-maia-accent"
          href={catalog.site + '/publish'} target="_blank" rel="noreferrer"
          title={'前往 ' + catalog.site + ' 上传并提交审核'}>到共享站上传 <ExternalLink size={14} /></a>}
      </header>
      <div className="mx-auto w-full max-w-7xl space-y-4 p-4">
        {selected ? (
          <Button size="sm" variant="ghost" onClick={() => setSelected('')}><ArrowLeft size={14} />返回工具列表</Button>
        ) : (
          <form className="flex flex-wrap items-center gap-2" onSubmit={event => {
            event.preventDefault()
            setPage(1)
            setQuery(input.trim())
            setRetry(value => value + 1)
          }}>
            <input type="search" aria-label="搜索在线工具" placeholder="搜索工具名称、用途或标签…"
              value={input} maxLength={100} onChange={event => setInput(event.target.value)}
              className="h-8 min-w-0 flex-1 max-w-md px-3 rounded border border-maia-border bg-maia-bg focus:border-maia-accent outline-none" />
            <Button variant="outline" size="sm" type="submit"><Search size={14} />搜索</Button>
            {catalog && !busy && !error && <span className="text-maia-text-muted">共 {catalog.total} 个工具</span>}
          </form>
        )}
        {busy ? <p role="status" className="text-maia-text-muted">正在读取共享站点…</p>
          : error ? <div role="alert" className="flex items-center gap-3 text-maia-danger">{error}
            <Button variant="outline" size="sm" onClick={() => setRetry(value => value + 1)}>重试</Button></div>
          : selected && tool ? <ToolDetails key={tool.id} tool={tool} />
          : catalog && <>
            {catalog.total === 0 && <p className="py-10 text-center text-maia-text-muted">
              {query ? '没有找到匹配的工具' : '共享站点还没有已发布的工具'}</p>}
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {catalog.items.map(item => <button key={item.id} onClick={() => setSelected(item.id)}
                className="rounded-lg border border-maia-border bg-maia-bg/50 p-4 text-left hover:border-maia-accent focus-visible:outline-maia-accent">
                <span className="flex items-center gap-2 font-semibold text-maia-text-heading"><Package size={16} />
                  {item.title}</span>
                <span className="my-2 block line-clamp-2 text-maia-text-secondary">{item.summary}</span>
                <span className="block text-maia-text-muted">{item.author.name} · {item.releases[0]?.version}</span>
                {item.tags.length > 0 && <span className="mt-2 block text-maia-accent">{item.tags.join(' · ')}</span>}
              </button>)}
            </div>
            {catalog.pages > 1 && <div className="flex items-center justify-center gap-3">
              <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage(page - 1)}><ChevronLeft size={14} />上一页</Button>
              <span>{page} / {catalog.pages}</span>
              <Button variant="outline" size="sm" disabled={page >= Math.min(catalog.pages, 1000)}
                onClick={() => setPage(page + 1)}>下一页<ChevronRight size={14} /></Button>
            </div>}
          </>}
      </div>
    </div>
  )
}

function ToolDetails({ tool }: { tool: MarketTool }) {
  const [pending, setPending] = useState('')
  const [error, setError] = useState('')

  async function download(id: string) {
    setPending(id)
    setError('')
    try {
      // 只向本站接口申请签名地址。浏览器直接领取附件，避免全局 fetch 将本地令牌带到 Hub。
      const { url } = await marketApi.download(id)
      const link = document.createElement('a')
      link.href = url
      link.referrerPolicy = 'no-referrer'
      link.click()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '获取下载地址失败')
    } finally {
      setPending('')
    }
  }

  return <section className="space-y-3 break-words">
    <h3 className="text-lg font-semibold text-maia-text-heading">{tool.title}</h3>
    <p className="text-maia-text-muted">{tool.author.name} · {tool.license}</p>
    <p className="whitespace-pre-wrap">{tool.description}</p>
    <h4 className="pt-2 font-semibold">发布版本</h4>
    {error && <p role="alert" className="text-maia-danger">{error}</p>}
    {tool.releases.map(release => <Card key={release.id}><CardBody className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong>{release.version}</strong>
        <Button size="sm" variant="outline" disabled={!!pending} onClick={() => download(release.id)}>
          <Download size={14} />{pending === release.id ? '正在获取链接…' : '下载此版本'}
        </Button>
      </div>
      <p className="text-maia-text-secondary">{release.fileName} · {formatFileSize(release.size)}</p>
      {release.size > 64 * 1024 * 1024 && <p className="text-maia-text-secondary">此包超过本地导入上限（64 MiB）</p>}
      {release.notes && <p className="whitespace-pre-wrap">版本说明：{release.notes}</p>}
      {release.dependencies && <p className="whitespace-pre-wrap">依赖：{release.dependencies}</p>}
      {release.minAppVersion && <p>最低平台版本：{release.minAppVersion}</p>}
      <p className="break-all text-xs text-maia-text-muted">文件 SHA-256：{release.sha256}</p>
    </CardBody></Card>)}
  </section>
}
