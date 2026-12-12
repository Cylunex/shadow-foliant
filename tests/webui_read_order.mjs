// Run the shipped Vue state and HTTP helper against deliberately out-of-order responses.
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { SourceTextModule } from 'node:vm'
import { setImmediate as tick } from 'node:timers/promises'

const root = new URL('../webui/static/', import.meta.url)
const vue = new URL('vendor/vue/vue.esm-browser.prod.js', root)
const modules = new Map()
async function source(url) {
  if (!modules.has(url.href)) {
    modules.set(url.href, readFile(url, 'utf8').then(text => new SourceTextModule(text, { identifier: url.href })))
  }
  return modules.get(url.href)
}
async function page(name, props = {}) {
  const mod = await source(new URL('pages/' + name + '.js', root))
  await mod.link((specifier, parent) => source(specifier === 'vue' ? vue : new URL(specifier, parent.identifier)))
  await mod.evaluate()
  const { compile } = (await source(vue)).namespace
  const component = mod.namespace.default
  // No DOM is installed. Keep entities as text while compiling template expressions.
  compile(component.template, { decodeEntities: raw => raw, onError: error => { throw error } })
  return component.setup(props)
}

globalThis.window = { addEventListener() {} }
const requests = []
// Keep resolving aborted requests so stale callbacks are exercised too.
globalThis.fetch = (url, options) => new Promise((resolve, reject) => {
  requests.push({ url, reject, method:options?.method ?? 'GET', signal:options?.signal,
    headers:options?.headers, body:options?.body,
    send: data => resolve({ ok: true, text: async () => JSON.stringify({ ok: true, data }) }) })
})
function take(path, method = 'GET') {
  const request = requests.shift()
  assert.equal(request?.url, 'api/' + path)
  assert.equal(request.method, method)
  return request
}

const screen = await page('screen')
const oldStrategy = screen.runWc('value')
const value = take('screen/strategy/value?top_n=10')
const newStrategy = screen.runWc('main_force')
const flow = take('screen/strategy/main_force?top_n=10')
flow.send({ rows: [{ symbol: '000002' }], msg: 'flow' })
await newStrategy
value.send({ rows: [{ symbol: '000001' }], msg: 'value' })
await oldStrategy
assert.equal(screen.w.strat, 'main_force')
assert.equal(screen.w.msg, 'flow')
assert.equal(screen.w.rows[0].symbol, '000002')
assert.equal(value.signal.aborted, true)

const firstStyle = screen.runMf(false)
const balanced = take('screen/multifactor?index=000300&n=15&style=balanced')
screen.setStyle('growth')
const growth = take('screen/multifactor?index=000300&n=15&style=growth')
balanced.reject(Error('obsolete'))
await firstStyle
assert.equal(screen.s.loading, true)
assert.equal(screen.s.err, '')
growth.send({ factors_used: ['roe'], top: [{ symbol: '000003' }] })
await tick()
assert.equal(screen.s.res.top[0].symbol, '000003')
assert.equal(screen.s.loading, false)
screen.s.index = '000905'
assert.equal(screen.s.res, null)
const ranking = screen.loadLatest()
const batch = take('screen/latest')
screen.loadLatest()
assert.equal(requests.length, 0)
batch.send({ status:'success', data:{ rows:[{symbol:'000004'}] } })
await ranking
assert.equal(screen.latestRows.value.length, 1)
const refresh = screen.loadLatest()
take('screen/latest').reject(Error('offline'))
await refresh
assert.equal(screen.latest.status, 'failed')
assert.equal(screen.latestRows.value.length, 0)

const history = await page('history')
history.r.code = '000001'
const records = history.doSearch()
history.r.code = '000002'
take('stock/000001/deep-analysis/history?limit=50').send([{stock_name:'sample'}])
await records
assert.equal(history.r.queriedCode, '000001')
const usage30 = history.loadUsage()
const month = take('llm/usage?days=30')
history.u.days = 7
const usage7 = history.loadUsage()
const week = take('llm/usage?days=7')
month.send({ days: 30 })
await usage30
assert.equal(history.u.loading, true)
assert.equal(history.u.data, null)
week.send({ days: 7 })
await usage7
assert.equal(history.u.data.days, 7)
history.h.dim = 'month'
const byMonth = history.loadDim()
const report = take('history/eval/by?dim=month&days=90')
history.h.dim = 'source'
await history.loadDim()
report.send({ report: 'obsolete month' })
await byMonth
assert.equal(history.dimReport.value, '暂无记录')

const market = await page('market')
const hot = market.go('hot')
const dates = take('market/trade-dates')
const dragon = market.go('dragon')
assert.equal(requests.length, 0)
dates.send(['2026-12-11'])
await tick()
const daily = take('market/dragon?date=2026-12-11')
market.go('inst')
const inst = take('market/lhb-inst?days=14')
inst.send([{ symbol: '000001' }])
await tick()
daily.send([{ symbol: '000002' }])
await Promise.all([hot, dragon])
assert.equal(market.rows.value[0].symbol, '000001')
const previousAi = market.runAi()
const ai = take('market/lhb-ai')
market.go('flash')
const sentiment = take('market/news-sentiment')
const flash = take('market/news')
ai.send({ analysis: 'institution report' })
await previousAi
assert.equal(market.mai.text, '')
market.go('news')
flash.reject(Error('obsolete flash'))
sentiment.send({ index: 80 })
await tick()
assert.equal(market.m.err, '')
assert.equal(market.m.loading, false)
assert.equal(market.rows.value.length, 0)
assert.equal(market.senti.index, null)
market.m.code = '000001'
const news = market.loadNews()
const oldNews = take('market/news/000001')
market.m.code = '000002'
oldNews.send([{title:'obsolete'}])
await news
assert.equal(market.rows.value.length, 0)
assert.equal(oldNews.signal.aborted, true)
assert.equal(requests.length, 0)

const sector = await page('sector')
const oldSource = sector.go('sina')
const sina = take('sector/board?source=sina')
const currentSource = sector.go('ths')
take('sector/board?source=ths').send([{name:'current'}])
await currentSource
sina.reject(Error('obsolete'))
await oldSource
assert.equal(sector.rows.value[0].name, 'current')
assert.equal(sector.m.err, '')

const bonds = await page('convertible')
const bondQuery = bonds.load(false)
const beforeEdit = take('convertible/screen?top_n=30&max_price=135&max_premium=40&min_rating=A%2B')
bonds.f.max_price = 120
beforeEdit.send({picks:[{code:'old'}],summary:{count:1}})
await bondQuery
assert.equal(bonds.m.summary, null)
assert.equal(bonds.m.picks, null)
assert.equal(bonds.m.loading, false)

const fund = await page('fund')
const initial = fund.loadDiag()
const diagnosis = take('fund/diagnose')
const marketView = take('fund/combined-view?basis=market')
const overlap = fund.loadOverlap()
const overlapView = take('fund/diagnose?overlap=true')
fund.cv.basis = 'cost'
const basis = fund.loadCombined()
const costView = take('fund/combined-view?basis=cost')
const duplicate = fund.loadCombined()
assert.equal(requests.length, 0)
costView.send({ basis: 'cost', total: 75 })
overlapView.send({ stock_overlap: [{ stock: '000001' }] })
await Promise.all([overlap, basis, duplicate])
marketView.send({ basis: 'market', total: 100 })
diagnosis.reject(Error('stale diagnosis'))
await initial
assert.equal(fund.cv.data.total, 75)
assert.equal(fund.dg.data.stock_overlap[0].stock, '000001')
assert.equal(fund.dg.err, '')
assert.equal(requests.length, 0)

globalThis.location = {hash:'#fund'}
fund.f.code = '1'
fund.search()
assert.equal(location.hash, '#fund?code=000001')
const oldIndex = fund.runVal()
const firstIndex = take('fund/valuation?index='+encodeURIComponent('沪深300'))
fund.vl.index = '中证500'
const newIndex = fund.runVal()
take('fund/valuation?index='+encodeURIComponent('中证500')).send({error:'指数暂不可用'})
await newIndex
firstIndex.send({pe:10})
await oldIndex
assert.equal(fund.vl.data, null)
assert.equal(fund.vl.err, '指数暂不可用')
fund.cp.codes = '000001，000002'
const comparison = fund.runCompare()
const oldPair = take('fund/compare?codes=000001%2C000002&lookback_days=0')
fund.cp.codes = '000003'
oldPair.send({funds:[{},{}]})
await comparison
assert.equal(fund.cp.data, null)
const oldScreen = fund.runScreen()
const previousFunds = take('fund/screen?type='+encodeURIComponent('股票型')+'&sort_by=r_1y&top_n=20')
fund.sc.n = 10
previousFunds.send([{code:'old'}])
await oldScreen
assert.equal(fund.sc.rows, null)

const stock = await page('stock', {initialCode:'000001'})
const stockRequest = stock.load()
const firstQuote = take('stock/000001')
stock.s.code = '000002'
stock.search()
assert.equal(location.hash, '#stock?code=000002')
assert.equal(stock.s.code, '000001')
firstQuote.send({name:'样例一'})
await stockRequest
take('stock/000001/kline').send([])
assert.equal(stock.s.loadedCode, '000001')
const backtest = stock.runBacktest()
const initialPeriod = take('stock/000001/backtest?strategy=enter&hold_days=10&stop_pct=8&target_pct=15')
stock.bt.hold = 20
initialPeriod.send({summary:{count:1},period:'obsolete'})
await backtest
assert.equal(stock.bt.res, null)
assert.equal(stock.bt.period, '')
const valuation = stock.runDcf()
const beforeDiscount = take('stock/000001/dcf?growth=0.1&years=5&terminal=0.03&discount=0.1')
stock.dcf.discount = 9
beforeDiscount.reject(Error('obsolete'))
await valuation
assert.equal(stock.dcf.err, '')
assert.equal(stock.dcf.loading, false)
assert.equal(requests.length, 0)

const monitor = await page('monitor')
const staleStocks = monitor.loadStocks()
const staleRead = take('monitor/stocks')
monitor.fill({symbol:'000001', entry_range:{min:5,max:8}})
const saving = monitor.save()
await monitor.save()
const save = take('monitor/stocks','POST')
assert.equal(requests.length, 0)
save.send({ok:true})
await saving
take('monitor/stocks').send([{symbol:'000001'}])
take('monitor/notifications').reject(Error('通知读取失败'))
await tick()
staleRead.send([])
await staleStocks
assert.equal(monitor.stocks.data[0].symbol, '000001')
assert.equal(monitor.notifs.err, '通知读取失败')
assert.match(monitor.m.msg, /已保存/)
assert.equal(monitor.m.err, '')

const trade = await page('trade')
const trades = 'portfolio/trade-records'
const recent = trade.load()
const lastMonth = take(trades + '?days=30')
trade.f.days = 0
const allTime = trade.load()
take(trades + '?days=0').send([{profit_loss:0.1}, {profit_loss:0.2}, {profit_loss:-0.3}])
await allTime
lastMonth.send([{profit_loss:1}])
await recent
assert.equal(trade.totalPnl.value, '0.00')
assert.equal(lastMonth.signal.aborted, true)

const { entry } = trade
Object.assign(entry, {code:'000001', name:'样例', quantity:100, price:10.1234, note:'样例成交'})
async function previewTrade(hash, prepared = 1, details = {}) {
  const pending = trade.previewEntry()
  const request = take(trades + '/preview', 'POST')
  const payload = JSON.parse(request.body)
  request.send({status:'ready', preview_hash:hash, prepared, rows:payload.rows, ...details})
  await pending
  return payload
}
await previewTrade('before-edit', 2, {rows:[{},{},{}], skipped_existing:1, effects:[{row:3},{row:1}]})
assert.deepEqual([...trade.includedRows.value], [3,1])
assert.equal(entry.preview.preview_hash, 'before-edit')
entry.quantity = 200
assert.equal(entry.preview, null)
assert.equal(trade.includedRows.value.size, 0)
assert.equal(entry.idempotency_key, '')
await trade.confirmEntry()
assert.equal(requests.length, 0)
await previewTrade('before-update-option')
entry.update_position = false
assert.equal(entry.preview, null)
await previewTrade('duplicate', 0)
assert.equal(entry.preview, null)
assert.equal(entry.ok, true)

const payload = await previewTrade('retry')
const attempt = trade.confirmEntry()
const submitted = take(trades, 'POST')
const key = submitted.headers['Idempotency-Key']
assert.ok(key)
assert.deepEqual(JSON.parse(submitted.body), {...payload, preview_hash:'retry', confirmed:true})
assert.equal(payload.update_position, false)
await trade.confirmEntry()
assert.equal(requests.length, 0)
submitted.reject(Error('timeout'))
await attempt
assert.equal(entry.ok, false)
assert.equal(entry.busy, false)
const retry = trade.confirmEntry()
const repeated = take(trades, 'POST')
assert.equal(repeated.headers['Idempotency-Key'], key)
assert.equal(repeated.body, submitted.body)
repeated.send({status:'failed', failed:1, imported:0})
await retry
assert.equal(entry.preview, null)
assert.equal(entry.ok, false)
assert.equal(entry.price, 10.1234)
assert.equal(entry.quantity, 200)
assert.equal(entry.note, '样例成交')
assert.equal(requests.length, 0)

// A read started before the write must not suppress its refresh, even with identical filters.
const inFlight = trade.load()
const beforeWrite = take(trades + '?days=0')
await previewTrade('updated')
const confirmation = trade.confirmEntry()
const write = take(trades, 'POST')
assert.notEqual(write.headers['Idempotency-Key'], key)
write.send({status:'success', imported:1, failed:0, positions_updated:0})
await confirmation
assert.equal(entry.ok, true)
assert.equal(entry.preview, null)
assert.equal(entry.quantity, null)
assert.equal(beforeWrite.signal.aborted, true)
take(trades + '?days=0').send([{id:2, profit_loss:0}])
take('trades/realized').send({count:1, total:0})
take('trades/behavior').send({score:80})
await tick()
beforeWrite.send([{id:1, profit_loss:42}])
await inFlight
assert.equal(trade.rows.value[0].id, 2)
assert.equal(trade.totalPnl.value, '0.00')
assert.equal(trade.realized.value.total, 0)
assert.equal(trade.behavior.value.score, 80)
assert.equal(requests.length, 0)

// Both drafts survive mode changes. A hidden table must never replace the visible trade.
Object.assign(entry,{price:20,quantity:300,note:'单笔草稿',batch:true})
await trade.previewEntry()
assert.equal(requests.length, 0)
assert.equal(entry.ok, false)
entry.table = '| 成交表 |'
const batchPayload = await previewTrade('batch')
assert.equal(batchPayload.rows, null)
assert.equal(batchPayload.update_position, true)
entry.batch = false
assert.equal(entry.preview, null)
const one = await previewTrade('single')
assert.equal(one.table, '')
assert.equal(one.update_position, false)
assert.equal(one.rows[0].quantity, 300)
entry.batch = true
assert.equal(entry.table, '| 成交表 |')
await previewTrade('confirmed-batch')

// Portfolio reads started before a successful trade cannot replace the refreshed positions.
const portfolio = await page('portfolio')
const stalePositions = take('portfolio/stocks')
const staleDaily = take('portfolio/daily-pnl?days=30')
const submitBatch = trade.confirmEntry()
take(trades,'POST').send({status:'success',imported:1,positions_updated:1})
await submitBatch
assert.equal(entry.table, '')
assert.equal(entry.note, '单笔草稿')
assert.equal(entry.quantity, 300)
take(trades+'?days=0').send([])
take('trades/realized').send({})
take('trades/behavior').send({})
take('portfolio/stocks').send([{code:'000001',mv:20},{code:'000002',mv:10}])
take('portfolio/daily-pnl?days=30').send({summary:{period_days:30}})
await tick()
stalePositions.send([{code:'obsolete'}])
staleDaily.reject(Error('obsolete'))
await tick()
assert.equal(portfolio.sortedStocks.value[0].code, '000001')
assert.deepEqual(portfolio.errors.holdings, [])
const header = portfolio.sortHeader({column:'mv',label:'市值'})
assert.equal(header.props['aria-sort'],'descending')
assert.equal(header.children[0].type,'button')
header.children[0].props.onClick()
assert.equal(portfolio.sortedStocks.value[0].code, '000002')
const retryPositions = portfolio.load('holdings')
take('portfolio/stocks').reject(Error('offline'))
take('portfolio/daily-pnl?days=30').send({})
await retryPositions
assert.equal(portfolio.p.stocks, null)
assert.match(portfolio.errors.holdings[0],/offline/)
trade.f.code='000001，000002 000003'
const filtered=trade.load()
take(trades+'?days=0&code=000001%2C000002%2C000003').send([])
await filtered
const reset=trade.resetFilters()
take(trades+'?days=30').send([])
await reset
assert.equal(trade.f.code,'')
assert.equal(requests.length,0)
