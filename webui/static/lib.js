// 共享工具:API 调用、格式化、图表助手(ECharts 走全局 window.echarts)

import { reactive, computed, h, ref, onActivated, onDeactivated, watch } from 'vue'

// 通用列表排序:点表头切换排序列/方向。数字、数字型字符串、文本(中文)都支持。
// 用法:const { sortHeader, sorted } = useSort(()=>state.rows, 'mv', -1)
//   模板表头:<component :is="sortHeader" :column="key" :label="title"/>
//   表体遍历 sorted.value 而非原数组。
export function useSort(getRows, defKey='', defDir=-1){
  const sort = reactive({ k:defKey, dir:defDir })
  function sortBy(k){ if(sort.k===k) sort.dir = -sort.dir; else { sort.k=k; sort.dir=-1 } }
  function sortHeader({column, label}){
    const active = sort.k === column
    const direction = sort.dir < 0 ? 'descending' : 'ascending'
    return h('th', {class:'sortable', scope:'col', 'aria-sort':active ? direction : undefined}, [
      h('button', {type:'button', onClick:()=>sortBy(column)}, [
        label, h('span', {'aria-hidden':'true'}, active ? (sort.dir<0?' ↓':' ↑') : ' ↕'),
      ]),
    ])
  }
  const sorted = computed(()=>{
    const arr = (getRows()||[]).slice()
    if(!sort.k) return arr
    arr.sort((a,b)=>{
      let va=a[sort.k], vb=b[sort.k]
      if(va==null && vb==null) return 0
      if(typeof va==='number' && typeof vb==='number') return sort.dir*(va-vb)
      const fa=parseFloat(va), fb=parseFloat(vb)
      const numeric = !isNaN(fa) && !isNaN(fb) && String(va).trim()!=='' && String(vb).trim()!==''
      if(numeric && fa!==fb) return sort.dir*(fa-fb)
      if(va==null) va=''; if(vb==null) vb=''
      return sort.dir*String(va).localeCompare(String(vb),'zh')
    })
    return arr
  })
  return { sort, sortBy, sortHeader, sorted }
}

// KeepAlive 为每个代码保存独立页面。写入后仅刷新当前页，其他页等再次打开时合并刷新。
const tradeRevision = ref(0)
export function tradesChanged(){ tradeRevision.value++ }
export function onTradesChanged(refresh){
  let active = true, seen = tradeRevision.value
  function sync(){
    if(!active || seen === tradeRevision.value)return
    seen = tradeRevision.value
    refresh()
  }
  watch(tradeRevision, sync, {flush:'sync'})
  onDeactivated(()=>{ active=false })
  onActivated(()=>{ active=true; sync() })
}

// 轻量 markdown → HTML(先转义防XSS,再处理标题/粗体/列表/换行)。LLM输出多为markdown。
export function mdLite(s){
  if(!s) return ''
  const esc = String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
  const out = []
  let inList = false
  for(let line of esc.split('\n')){
    let m
    if((m = line.match(/^#{1,3}\s+(.*)$/))){ if(inList){out.push('</ul>');inList=false} out.push('<h4 style="margin:10px 0 4px">'+inline(m[1])+'</h4>'); continue }
    if((m = line.match(/^\s*[-*•]\s+(.*)$/)) || (m = line.match(/^\s*\d+[\.、]\s+(.*)$/))){ if(!inList){out.push('<ul style="margin:4px 0 4px 18px">');inList=true} out.push('<li>'+inline(m[1])+'</li>'); continue }
    if(inList){out.push('</ul>');inList=false}
    out.push(line.trim()? '<div>'+inline(line)+'</div>' : '<div style="height:6px"></div>')
  }
  if(inList) out.push('</ul>')
  function inline(t){ return t.replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/`(.+?)`/g,'<code>$1</code>') }
  return out.join('')
}

export async function api(path, opts){
  // 统一接口前缀:任何写法都规整为「相对」路径 api/xxx
  //  · 兼容历史三种写法:'/api/xxx'、'api/xxx'、'xxx'(genome 页就是裸 'strategy-genome/..')
  //  · 关键:用相对路径(无前导 /),浏览器基于当前文档 URL 解析。本应用是 hash 路由,
  //    pathname 不变 → 部署在 nginx 子路径(如 /stock/)时,fetch('api/x') 自动解析为
  //    /stock/api/x,单个 `location /stock/` 即可转发「页面+静态+接口」全部,无需为 /api 单配规则;
  //    本地根路径(localhost:8601/)下解析为 /api/x,照常工作。
  let p = String(path).replace(/^\/+/, '').replace(/^api\//, '')
  const r = await fetch('api/' + p, opts)
  if(r.status === 401){
    const here = location.pathname + location.search + location.hash
    location.assign('/auth/login?return_to=' + encodeURIComponent(here))
    throw new Error('登录已失效')
  }
  let j
  try { j = JSON.parse(await r.text()) }
  catch { throw new Error(r.ok ? '服务返回了无法读取的数据' : `请求失败（HTTP ${r.status}）`) }
  if(!r.ok || !j?.ok) {
    const message = typeof j?.error === 'string' ? j.error : typeof j?.detail === 'string' ? j.detail : ''
    throw new Error(message || (r.ok ? '请求失败' : `请求失败（HTTP ${r.status}）`))
  }
  return j.data
}

// 每个结果区独立管理 GET。重复点击复用在途请求，传空路径清空并取消。
export function latestRead(state, empty = {data:null}, project = data => ({data})){
  let active
  return function read(path){
    if(path && active?.path === path) return active.promise
    active?.controller.abort()
    active = null
    Object.assign(state, empty, {loading:Boolean(path), err:''})
    if(!path) return

    const request = {path, controller:new AbortController()}
    active = request
    // 即使响应在取消之前已到达，旧请求也不能写数据、报错或熄灭新请求的加载状态。
    request.promise = api(path, {signal:request.controller.signal}).then(data=>{
      if(active === request) Object.assign(state, project(data))
    }).catch(error=>{
      if(active === request) state.err = error.message || String(error)
    }).finally(()=>{
      if(active === request){
        state.loading = false
        active = null
      }
    })
    return request.promise
  }
}

export function symbolHref(page, code){
  const value=String(code??'')
  return /^[0-9]{6}$/.test(value)?`#${page}?code=${value}`:undefined
}

export async function loadHeldStockCodes(){
  const stocks = await api('/api/portfolio/stocks')
  const codes = stocks.map(stock => stock.code).filter(Boolean)
  if(!codes.length) throw new Error('当前没有股票持仓')
  return codes.join(' ')
}

export const fmt  = v => (v==null||v==='')?'—':(+v).toFixed(2)
export const fmt4 = v => (v==null)?'—':(+v).toFixed(4)
export const pct  = v => (v==null)?'—':((v>=0?'+':'')+(v*100).toFixed(2)+'%')
export const money= v => (v==null||v==='')?'—':(+v).toLocaleString('zh',{minimumFractionDigits:2,maximumFractionDigits:2})
// A股惯例:红涨绿跌 —— 正(涨)→红,负(跌)→绿(与欧美相反)
export const cls  = v => v==null||Number(v)===0?'':(Number(v)>0?'red':'green')

// 字段名 → 中文表头(通用表格用;查不到回退原名)
const ZH = {
  trade_date:'交易日',
  net_hgt:'沪净流入', net_sgt:'深净流入', net_tgt:'港股通净', source:'来源', last_time:'更新时间',
  // 通用
  date:'日期', code:'代码', name:'名称', symbol:'代码', price:'现价', close:'收盘',
  current_price:'现价', open:'开盘', high:'最高', low:'最低', volume:'成交量', amount:'成交额',
  change_pct:'涨跌%', change_amt:'涨跌额', pct:'涨跌%', turnover_pct:'换手%', mcap_yi:'市值(亿)',
  pe_ttm:'市盈率', pe:'市盈率', pb:'市净率', roe:'ROE', peg:'PEG', composite:'综合分', rank:'排名',
  revenue_growth:'营收增速', profit_growth:'净利增速', debt_ratio:'负债率', dividend_yield:'股息率',
  momentum:'动量', volatility:'波动', ocf:'经营现金流', net_inflow:'主力净流入',
  // 监测 / 通知
  entry_range:'进场区间', take_profit:'止盈', stop_loss:'止损', notification_enabled:'通知',
  quant_enabled:'量化', created_at:'创建时间', triggered_at:'触发时间', updated_at:'更新时间',
  type:'类型', message:'内容', is_read:'已读', stock_id:'股票', id:'ID', note:'备注',
  // 基金
  unit_nav:'单位净值', acc_nav:'累计净值', nav:'净值', gsz:'估算净值', gszzl:'估算涨跌%',
}
export const zh = k => ZH[k] || k

// 枚举/分类值 → 中文显示
const VAL = {
  entry: '进场', take_profit: '止盈', stop_loss: '止损',
  BUY: '买入', SELL: '卖出', HOLD: '持有',
  success: '成功', error: '失败', skipped: '跳过', running: '运行中',
  buy: '买入', sell: '卖出', hold: '持有',
}

// 通用表格单元格显示:数字去浮点噪声(≤4位小数),枚举值中文化,对象转片段
export function cell(v) {
  if (v == null || v === '') return '—'
  if (typeof v === 'number') {
    if (Number.isInteger(v)) return v.toLocaleString('zh')
    const r = Math.round(v * 10000) / 10000   // 去 1.89000000001 噪声
    return Math.abs(r) >= 10000 ? r.toLocaleString('zh', { maximumFractionDigits: 2 }) : String(r)
  }
  if (typeof v === 'string') return VAL[v] || v
  if (typeof v === 'object') return JSON.stringify(v).slice(0, 60)
  return '' + v
}

const charts = new WeakMap()
const pendingCharts = new WeakMap()
let chartLibrary

function loadCharts(){
  if(!chartLibrary){
    chartLibrary=new Promise((resolve,reject)=>{
      const script=document.createElement('script')
      script.src='./vendor/echarts/echarts.min.js'
      script.onload=()=>window.echarts ? resolve() : reject()
      script.onerror=reject
      document.head.appendChild(script)
    }).catch(error=>{
      chartLibrary=null
      throw error
    })
  }
  return chartLibrary
}

// Keep only the newest request per element while the vendor script is loading.
function deferChart(el, draw){
  pendingCharts.set(el,draw)
  loadCharts().then(()=>{
    if(pendingCharts.get(el)!==draw)return
    pendingCharts.delete(el)
    draw()
  },()=>{
    if(pendingCharts.get(el)!==draw)return
    const button=document.createElement('button')
    button.textContent='图表加载失败，重试'
    button.onclick=()=>{button.remove();draw()}
    el.replaceChildren(button)
  })
}

const chartObserver=typeof ResizeObserver==='undefined'?null:new ResizeObserver(entries=>{
  for(const {target,contentRect} of entries){
    if(contentRect.width && contentRect.height)charts.get(target)?.resize()
  }
})
function _inst(el){
  let chart=charts.get(el)
  if(!chart){
    el.replaceChildren()
    chart=window.echarts.init(el)
    charts.set(el,chart)
    chartObserver?.observe(el)
  }
  return chart
}

export function disposeChart(el){
  chartObserver?.unobserve(el)
  pendingCharts.delete(el)
  charts.get(el)?.dispose()
  charts.delete(el)
}

// 读 CSS 主题变量(亮/暗主题切换时图表配色自适应,缺省回退暗色值)
function _cv(name, fb){ const v=getComputedStyle(document.documentElement).getPropertyValue(name).trim(); return v||fb }

export function lineChart(el, data, xKey, yKey, color){
  if(!el)return
  if(!window.echarts)return deferChart(el,()=>lineChart(el,data,xKey,yKey,color))
  const c = _inst(el)
  const muted=_cv('--muted','#8b93ad'), line=_cv('--line','#2a3350'), accent=color||_cv('--accent','#4f7cff')
  c.setOption({
    backgroundColor:'transparent', grid:{left:54,right:18,top:18,bottom:30},
    tooltip:{trigger:'axis'},
    xAxis:{type:'category',data:data.map(d=>d[xKey]),axisLabel:{color:muted},axisLine:{lineStyle:{color:line}}},
    yAxis:{type:'value',scale:true,axisLabel:{color:muted},splitLine:{lineStyle:{color:line}}},
    series:[{type:'line',showSymbol:false,smooth:true,data:data.map(d=>d[yKey]),
      lineStyle:{color:accent,width:2},areaStyle:{color:'rgba(79,124,255,.12)'}}]
  }, true)
  c.resize()
}

export function stockHistoryChart(el, data){
  if(!el)return
  if(!window.echarts)return deferChart(el,()=>stockHistoryChart(el,data))
  const rows=data.filter(row=>row&&typeof row.date==='string'&&Number.isFinite(row.close))
  const candles=rows.map(({open,close,low,high})=>{
    if(![open,close,low,high].every(Number.isFinite)||low>Math.min(open,close)||high<Math.max(open,close))return null
    return [open,close,low,high]
  })
  const hasCandles=candles.some(Boolean)
  const dates=rows.map(row=>row.date)
  const muted=_cv('--muted','#8b93ad'), line=_cv('--line','#2a3350')
  const up=_cv('--danger','#e05353'), down=_cv('--success','#26c281')
  const validVolume=row=>Number.isFinite(row.volume)&&row.volume>=0
  const hasVolume=rows.some(validVolume)
  const xAxis={type:'category',data:dates,axisLabel:{color:muted},axisLine:{lineStyle:{color:line}}}
  const yAxis={type:'value',scale:true,axisLabel:{color:muted},splitLine:{lineStyle:{color:line}}}
  const series=[]
  if(hasCandles)series.push({
    name:'日 K',type:'candlestick',data:candles.map(values=>values??'-'),
    itemStyle:{color:up,color0:down,borderColor:up,borderColor0:down},
  })
  if(!hasCandles||candles.some(value=>value===null))series.push({
    name:hasCandles?'仅有收盘价':'收盘价',
    type:hasCandles?'scatter':'line',
    data:rows.map((row,index)=>candles[index]?null:row.close),
    itemStyle:{color:_cv('--accent','#4f7cff')},
  })
  for(const [period,color] of [[5,'#e4a839'],[20,'#8a88e5'],[60,'#51a6dd']]){
    if(rows.length<period)continue
    series.push({
      name:'MA'+period,type:'line',showSymbol:false,
      data:rows.map((_,index)=>index+1<period?null:rows.slice(index+1-period,index+1)
        .reduce((sum,row)=>sum+row.close,0)/period),
      lineStyle:{color,width:1},
    })
  }
  if(hasVolume)series.push({
    name:'成交量（股）',type:'bar',xAxisIndex:1,yAxisIndex:1,
    data:rows.map(row=>{
      if(!validVolume(row))return null
      const color=!Number.isFinite(row.open)||row.close===row.open?muted:row.close>row.open?up:down
      return {value:row.volume,itemStyle:{color}}
    }),
  })
  const chart=_inst(el)
  chart.setOption({
    animation:false,tooltip:{trigger:'axis'},legend:{textStyle:{color:muted}},
    grid:hasVolume?[{left:68,right:16,top:34,height:'50%'},{left:68,right:16,top:'68%',bottom:28}]
      :{left:68,right:16,top:34,bottom:28},
    xAxis:hasVolume?[{...xAxis,axisLabel:{show:false}},{...xAxis,gridIndex:1}]:xAxis,
    yAxis:hasVolume?[yAxis,{...yAxis,gridIndex:1,scale:false}]:yAxis,
    axisPointer:{link:[{xAxisIndex:'all'}]},
    dataZoom:[{type:'inside',xAxisIndex:hasVolume?[0,1]:[0]}],series,
  },true)
  chart.resize()
}

export function pieChart(el, entries){
  if(!el)return
  if(!window.echarts)return deferChart(el,()=>pieChart(el,entries))
  const c = _inst(el)
  c.setOption({
    backgroundColor:'transparent',
    tooltip:{trigger:'item',formatter:'{b}: {d}%'},
    series:[{type:'pie',radius:['45%','72%'],
      data:entries.map(([k,v])=>({name:k,value:+(v*100).toFixed(1)})),
      label:{color:_cv('--txt','#e6e9f2')}}]
  }, true)
  c.resize()
}

if(!chartObserver)window.addEventListener('resize', ()=>{
  document.querySelectorAll('.chart').forEach(el=>{ const c=charts.get(el); if(c) c.resize() })
})
