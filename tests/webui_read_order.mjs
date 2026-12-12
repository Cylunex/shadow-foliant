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
async function page(name) {
  const mod = await source(new URL('pages/' + name + '.js', root))
  await mod.link((specifier, parent) => source(specifier === 'vue' ? vue : new URL(specifier, parent.identifier)))
  await mod.evaluate()
  const { compile } = (await source(vue)).namespace
  const component = mod.namespace.default
  // No DOM is installed. Keep entities as text while compiling template expressions.
  compile(component.template, { decodeEntities: raw => raw, onError: error => { throw error } })
  return component.setup({})
}

globalThis.window = { addEventListener() {} }
const requests = []
// Keep resolving aborted requests so stale callbacks are exercised too.
globalThis.fetch = (url, options) => new Promise((resolve, reject) => {
  assert.equal(options?.method ?? 'GET', 'GET')
  requests.push({ url, reject, signal: options?.signal,
    send: data => resolve({ ok: true, text: async () => JSON.stringify({ ok: true, data }) }) })
})
function take(path) {
  const request = requests.shift()
  assert.equal(request?.url, 'api/' + path)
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
assert.equal(requests.length, 0)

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
