import { reactive, computed, onMounted, onUnmounted, watch } from 'vue'
import { api, latestRead, zh, cell, useSort } from '../lib.js'

const TABS = [
  { k: 'flash', t: '财经快讯' }, { k: 'hot', t: '热门题材' },
  { k: 'dragon', t: '龙虎榜' }, { k: 'inst', t: '龙虎榜·机构' }, { k: 'news', t: '个股新闻' },
]
const DATED = new Set(['hot', 'dragon'])   // 支持按日期查询的 tab

export default {
  template: `
  <div>
    <div class="h1">📡 市场</div>
    <p class="sub">财经快讯 / 热门题材 / 龙虎榜 / 个股新闻 一站式。</p>
    <div class="tabs">
      <button type="button" :aria-pressed="cur===t.k" v-for="t in tabs" :key="t.k" class="tab" :class="{active:cur===t.k}" @click="go(t.k)">{{t.t}}</button>
      <button v-if="cur==='flash'||cur==='inst'" class="ghost" style="margin-left:auto" :disabled="mai.loading" @click="runAi">{{mai.loading?'研判中…':'🤖 AI研判'}}</button>
    </div>
    <div v-if="mai.err" class="err">{{mai.err}}</div>
    <div v-if="mai.text&&(cur==='flash'||cur==='inst')" class="card" style="border-left:3px solid var(--accent)">
      <h3>🤖 AI 研判 <span style="color:var(--muted);font-weight:400;font-size:12px">{{mai.provider}}</span></h3>
      <pre style="white-space:pre-wrap;color:var(--txt);margin:0;font:13px/1.7 inherit">{{mai.text}}</pre>
    </div>
    <div v-if="dated" class="card"><div class="row">
      <div><label>日期</label>
        <select v-model="m.date" @change="reload">
          <option v-for="d in m.dates" :value="d">{{d}}</option>
        </select>
      </div>
      <span class="pill">默认最新交易日</span>
    </div></div>
    <div v-if="cur==='news'" class="card"><div class="row">
      <div><label for="news-code">股票代码</label><input id="news-code" v-model.trim="m.code" @keyup.enter="loadNews" inputmode="numeric" placeholder="如 600519"/></div>
      <button :disabled="m.loading" @click="loadNews">{{m.loading?'加载中…':'查新闻'}}</button>
    </div></div>
    <div v-if="m.err" class="err" role="alert">{{m.err}} <button class="ghost" @click="cur==='news'?loadNews():go(cur)">重试</button></div>
    <div class="card">
      <div v-if="m.loading" class="loading" role="status">加载中…</div>
      <div v-else-if="cur==='news'&&!m.err&&m.data===null" class="loading">输入股票代码后按回车或点击查新闻。</div>
      <!-- 财经快讯:新闻流 -->
      <div v-else-if="cur==='flash'&&!m.err">
        <div v-if="senti.index!=null" style="display:flex;gap:16px;align-items:center;padding:10px 12px;margin-bottom:12px;background:var(--panel2);border-radius:9px">
          <div><span style="color:var(--muted);font-size:12px">新闻情绪</span>
            <span style="font-size:22px;font-weight:700;margin-left:8px" :class="senti.index>=60?'red':(senti.index<=40?'green':'')">{{senti.index}}</span>
            <b style="margin-left:6px" :class="senti.index>=60?'red':(senti.index<=40?'green':'')">{{senti.class}}</b></div>
          <div style="color:var(--muted);font-size:13px">利好 {{senti.positive}} · 利空 {{senti.negative}}（{{senti.total_news}} 条快讯关键词计数）</div>
        </div>
        <div v-for="(n,i) in rows" :key="i" style="padding:11px 0;border-bottom:1px solid var(--line)">
          <div style="display:flex;gap:12px;align-items:baseline">
            <a v-if="n.url" :href="n.url" target="_blank" rel="noopener" style="color:var(--txt);font-weight:600;text-decoration:none;flex:1">{{n.title}}</a>
            <b v-else style="flex:1">{{n.title}}</b>
            <span style="color:var(--muted);font-size:12px;white-space:nowrap">{{n.time}}</span>
          </div>
          <div v-if="n.summary&&n.summary!==n.title" style="color:var(--muted);margin-top:5px;font-size:13px;line-height:1.65">{{n.summary}}</div>
        </div>
        <div v-if="!rows.length" class="loading">暂无快讯(财经快讯源暂不可达)。</div>
      </div>
      <!-- 其他:通用表格 -->
      <div v-else-if="rows.length" class="table-wrap" tabindex="0" aria-label="市场数据"><table><thead><tr><component :is="sortHeader" v-for="c in cols" :key="c" :column="c" :label="zh(c)"/></tr></thead>
        <tbody><tr v-for="(r,i) in sorted" :key="i"><td v-for="c in cols">{{cell(r[c])}}</td></tr></tbody></table></div>
      <div v-else-if="!m.err" class="loading">暂无数据。</div>
    </div>
  </div>`,
  setup() {
    const m = reactive({ data: [], code: '600519', date: '', dates: [], err: '', loading: false })
    const cur = reactive({ v: 'flash' })
    const senti = reactive({ index: null, class: '', positive: 0, negative: 0, total_news: 0 })
    const readSentiment = latestRead(senti, {index:null}, result => result)
    const mai = reactive({ text: '', provider: '', err: '', loading: false })
    const readAi = latestRead(mai, {text:'', provider:''}, result =>
      result.error ? {err:result.error} : {text:result.analysis, provider:result.provider})
    function runAi() {
      return readAi(cur.v === 'inst' ? '/api/market/lhb-ai' : '/api/market/news-ai')
    }
    const rows = computed(() => Array.isArray(m.data) ? m.data : [])
    const cols = computed(() => rows.value.length ? Object.keys(rows.value[0]) : [])
    const dated = computed(() => DATED.has(cur.v))
    const { sort, sortHeader, sorted } = useSort(() => rows.value, '', 1)

    const load = latestRead(m, {data:null}, data => ({data:data || []}))
    watch(()=>m.code,()=>{ if(cur.v==='news')load() },{flush:'sync'})
    let dateRequest, revision = 0
    function ensureDates() {
      if (!dateRequest) {
        dateRequest = api('/api/market/trade-dates').then(dates => {
          m.dates = dates || []
          if (m.dates.length && !m.date) m.date = m.dates[0]
        }).catch(() => {}).finally(() => { dateRequest = null })
      }
      return dateRequest
    }
    function urlFor(k) {
      if (k === 'flash') return '/api/market/news'
      if (k === 'hot') return '/api/market/hot' + (m.date ? '?date=' + m.date : '')
      if (k === 'dragon') return '/api/market/dragon' + (m.date ? '?date=' + m.date : '')
      if (k === 'inst') return '/api/market/lhb-inst?days=14'
      return null
    }
    async function go(k) {
      if (cur.v === k && m.loading) return
      const current = ++revision
      if (cur.v !== k) {
        sort.k = ''
        readAi()
      }
      cur.v = k
      readSentiment(k === 'flash' ? '/api/market/news-sentiment' : null)
      if (DATED.has(k) && !m.dates.length) {
        load()
        m.loading = true
        await ensureDates()
        if (current !== revision) return
      }
      return load(urlFor(k))
    }
    function reload() { return load(urlFor(cur.v)) }
    function loadNews() {
      if(!m.code.trim()){m.err='请填写股票代码';return}
      return load('/api/market/news/' + encodeURIComponent(m.code.trim()))
    }
    onMounted(() => go('flash'))
    onUnmounted(() => {
      ++revision
      load()
      readAi()
      readSentiment()
    })
    return { m, senti, mai, runAi, tabs: TABS, cur: computed(() => cur.v), dated, rows, cols, sorted, sortHeader, go, reload, loadNews, zh, cell }
  }
}
