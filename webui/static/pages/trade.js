import { reactive, ref, onMounted, computed, watch, toRefs } from 'vue'
import { api, fmt, fmt4, money, cls, useSort, symbolHref, latestRead, tradesChanged, onTradesChanged } from '../lib.js'

const COLS = [
  { k: 'trade_time', t: '时间' }, { k: 'trade_type', t: '方向' },
  { k: 'stock_code', t: '代码' }, { k: 'stock_name', t: '名称' },
  { k: 'price', t: '价格' }, { k: 'quantity', t: '数量' },
  { k: 'amount', t: '金额' }, { k: 'commission', t: '佣金' }, { k: 'tax', t: '印花税' },
  { k: 'profit_loss', t: '盈亏' }, { k: 'source', t: '来源' },
]

export default {
  props:{initialCode:String},
  template: `
  <div>
    <div class="h1">📋 成交记录</div>
    <p class="sub">股票买卖成交记录与持仓变动日志。录入前先预览，确认后才更新成交与持仓。</p>
    <div class="card" style="margin-bottom:14px">
      <h3>录入成交</h3>
      <fieldset :disabled="entry.busy" style="border:0;padding:0;margin:0;min-width:0">
      <div class="tabs" role="group" aria-label="成交录入方式">
        <button type="button" class="tab" :class="{active:!entry.batch}" :aria-pressed="!entry.batch" @click="entry.batch=false">单笔录入</button>
        <button type="button" class="tab" :class="{active:entry.batch}" :aria-pressed="entry.batch" @click="entry.batch=true">批量粘贴</button>
      </div>
      <label v-if="entry.batch">Markdown 成交表
        <textarea v-model="entry.table" rows="5" style="width:100%;margin-top:8px" placeholder="| 成交时间 | 股票代码 | 股票名称 | 成交价 | 成交量 | 交易类型 |"></textarea>
      </label>
      <div v-else class="row" style="gap:8px;flex-wrap:wrap;align-items:end">
        <div><label for="trade-code">代码</label><input v-model.trim="entry.code" id="trade-code" maxlength="6" placeholder="600519" style="width:105px"/></div>
        <div><label for="trade-name">名称</label><input v-model.trim="entry.name" id="trade-name" placeholder="可选" style="width:120px"/></div>
        <div><label for="trade-trade_type">方向</label><select v-model="entry.trade_type" id="trade-trade_type" style="width:86px"><option>买入</option><option>卖出</option></select></div>
        <div><label for="trade-price">成交价</label><input type="number" min="0" step="0.0001" v-model.number="entry.price" id="trade-price" style="width:110px"/></div>
        <div><label for="trade-quantity">数量</label><input type="number" min="1" step="1" v-model.number="entry.quantity" id="trade-quantity" style="width:100px"/></div>
        <div><label for="trade-trade_time">成交时间</label><input type="datetime-local" v-model="entry.trade_time" id="trade-trade_time" style="width:190px"/></div>
        <div><label for="trade-commission">佣金</label><input type="number" min="0" step="0.01" v-model.number="entry.commission" id="trade-commission" style="width:90px"/></div>
        <div><label for="trade-tax">印花税</label><input type="number" min="0" step="0.01" v-model.number="entry.tax" id="trade-tax" style="width:90px"/></div>
        <div><label for="trade-note">备注</label><input v-model.trim="entry.note" id="trade-note" maxlength="200" style="width:150px"/></div>
      </div>
      <label style="display:flex;gap:6px;align-items:center;margin:10px 0">
        <input type="checkbox" v-model="syncPosition" style="width:auto"/> 同步更新股票持仓
      </label>
      </fieldset>
      <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
        <button :disabled="entry.busy" @click="previewEntry">{{entry.busy&&!entry.preview?'校验中…':'预览成交'}}</button>
        <span v-if="entry.message" :role="entry.ok?'status':'alert'" :class="entry.ok?'pill':'err'" style="white-space:normal">{{entry.message}}</span>
      </div>
      <div v-if="entry.preview" style="margin-top:12px">
        <div class="sub" style="margin-bottom:6px">批次 {{entry.preview.batch_id}} · 将录入 {{entry.preview.prepared}} 笔<span v-if="entry.preview.skipped_existing">，跳过重复 {{entry.preview.skipped_existing}} 笔</span>。请核对成交与持仓变动。</div>
        <div v-if="entry.preview.rows?.length" class="table-wrap" tabindex="0" aria-label="成交预览"><table>
          <thead><tr><th>行号</th><th>时间</th><th>方向</th><th>代码</th><th>名称</th><th>价格</th><th>数量</th><th>金额</th></tr></thead>
          <tbody><tr v-for="(x,i) in entry.preview.rows" :key="i">
            <td>{{i+1}}<span v-if="entry.preview.skipped_existing && !includedRows.has(i+1)" class="sub">（重复，跳过）</span></td>
            <td>{{x.trade_time||'当前时间'}}</td><td :class="x.trade_type==='买入'?'red':'green'">{{x.trade_type}}</td>
            <td>{{x.code}}</td><td>{{x.name}}</td><td>{{fmt4(x.price)}}</td><td>{{x.quantity}}</td><td>{{money(x.amount)}}</td>
          </tr></tbody>
        </table></div>
        <div v-if="entry.preview.effects?.length" class="table-wrap" tabindex="0" aria-label="持仓变动" style="margin-top:8px"><table>
          <thead><tr><th>行号</th><th>代码</th><th>持仓前</th><th>持仓后</th><th>费用</th><th>现金净影响</th><th>模式</th></tr></thead>
          <tbody><tr v-for="x in entry.preview.effects" :key="'effect-'+x.row">
            <td>{{x.row}}</td><td>{{x.code}}</td><td>{{x.position_before}}</td><td>{{x.position_after}}</td>
            <td>{{money(x.fees)}}</td><td :class="cls(x.net_cash_effect)">{{money(x.net_cash_effect)}}</td>
            <td>{{x.position_effect==='record_only'?'仅记历史':'更新持仓'}}</td>
          </tr></tbody>
        </table></div>
        <div v-if="entry.preview.warnings&&entry.preview.warnings.length" class="sub" style="color:var(--amber);margin-top:6px">{{entry.preview.warnings.join('；')}}</div>
        <button style="margin-top:10px" :disabled="entry.busy" @click="confirmEntry">{{entry.busy?'正在录入…':syncPosition?'确认录入并更新持仓':'确认仅记流水'}}</button>
      </div>
    </div>
    <form class="row" aria-label="筛选成交记录" @submit.prevent="load" style="gap:8px;margin-bottom:12px;flex-wrap:wrap;align-items:center">
      <input v-model.trim="f.code" type="search" aria-label="筛选股票代码" placeholder="代码，逗号分隔" style="width:165px"/>
      <select v-model="f.ttype" aria-label="筛选成交方向" @change="load">
        <option value="">全部方向</option>
        <option value="买入">买入</option>
        <option value="卖出">卖出</option>
      </select>
      <select v-model.number="f.days" aria-label="筛选日期范围" @change="load">
        <option :value="7">7天</option>
        <option :value="30">30天</option>
        <option :value="90">90天</option>
        <option :value="365">1年</option>
        <option :value="0">全部</option>
      </select>
      <button class="ghost" type="submit" :disabled="busy">{{busy?'查询中…':'查询'}}</button>
      <button v-if="f.code||f.ttype||f.days!==30" class="ghost" type="button" @click="resetFilters">重置筛选</button>
      <span v-if="rows" class="pill">显示 {{rows.length}} 条{{rows.length===200?"（最多 200 条）":""}}</span>
      <span v-if="totalPnl" class="pill">当前列表盈亏 {{totalPnl}}</span>
    </form>
    <div v-if="realized" class="card" style="margin-bottom:12px;padding:10px 14px">
      <b>💰 全部成交累计已实现盈亏</b>
      <span :class="cls(realized.total)" style="margin-left:8px;font-weight:600">
        {{realized.total>0?'+':''}}{{money(realized.total)}}</span>
      <span class="sub" style="margin-left:12px">
        {{realized.count}}笔 · 胜率{{realized.win_rate}}%<template v-if="realized.profit_factor"> · 盈亏比{{realized.profit_factor}}</template>
      </span>
    </div>
    <div v-if="behavior && !behavior.error" class="card" style="margin-bottom:12px">
      <h3>🪞 交易行为诊断
        <span :style="{fontWeight:700,marginLeft:8,color:behavior.score>=80?'var(--accent)':behavior.score>=60?'var(--amber)':'var(--danger,#e5534b)'}">{{behavior.score}}分</span>
        <span class="sub" style="margin-left:8px">{{behavior.summary}}</span>
      </h3>
      <div class="sub" style="margin-bottom:6px">
        {{behavior.n_trips}}回合 胜率{{behavior.win_rate}}% 盈亏比{{behavior.profit_factor}} ·
        盈利单 {{behavior.avg_win_pct}}%/{{behavior.avg_win_hold}}天 亏损单 {{behavior.avg_loss_pct}}%/{{behavior.avg_loss_hold}}天
      </div>
      <table style="width:100%"><tbody>
        <tr v-for="r in behavior.rules" :key="r.key" style="border-bottom:1px solid var(--bdr)">
          <td style="width:24px">{{r.severity==='alert'?'🔴':r.severity==='warn'?'🟡':'🟢'}}</td>
          <td style="width:96px"><b>{{r.name}}</b></td>
          <td style="color:var(--muted)">{{r.detail}}<span v-if="r.suggestion" style="color:var(--amber)"> → {{r.suggestion}}</span></td>
        </tr>
      </tbody></table>
    </div>
    <div v-if="err" class="err" role="alert">{{err}} <button type="button" class="ghost" @click="load">重试查询</button></div>
    <div v-if="rows?.length" class="table-wrap" tabindex="0" aria-label="成交记录"><table>
      <thead><tr>
        <component :is="sortHeader" v-for="c in cols" :key="c.k" :column="c.k" :label="c.t"/>
      </tr></thead>
      <tbody><tr v-for="x in sorted" :key="x.id">
        <td>{{(x.trade_time||'').slice(0,16)}}</td>
        <td :class="x.trade_type==='买入'?'red':'green'">{{x.trade_type}}</td>
        <td><a class="link" :href="symbolHref('stock',x.stock_code)">{{x.stock_code}}</a></td><td>{{x.stock_name}}</td>
        <td>{{fmt4(x.price)}}</td><td>{{x.quantity}}</td>
        <td>{{money(x.amount)}}</td><td>{{fmt(x.commission)}}</td><td>{{fmt(x.tax)}}</td>
        <td :class="cls(x.profit_loss)">{{x.profit_loss!=null?(x.profit_loss>0?'+':'')+fmt(x.profit_loss):'—'}}</td>
        <td>{{x.source||''}}</td>
      </tr></tbody>
    </table></div>
    <div v-else-if="!err" class="loading" role="status">{{busy?'正在读取成交记录…':rows?'没有符合条件的成交记录':'筛选条件已改变，请按回车或点击查询'}}</div>
  </div>`,
  setup(props){
    const f = reactive({ code:props.initialCode||'', ttype:'', days:30 })
    const list = reactive({ rows:null, loading:false, err:'' })
    const { rows, loading:busy, err } = toRefs(list)
    const readRows = latestRead(list, {rows:null}, data=>({rows:data||[]}))
    const { sortHeader, sorted } = useSort(()=> rows.value, 'trade_time', -1)
    const totalPnl = computed(()=>{
      const sales = (rows.value||[]).filter(x=>x.profit_loss!=null)
      if(!sales.length)return ''
      const sum = sales.reduce((total,x)=>total+Math.round(x.profit_loss*100),0)/100
      return (sum>0?'+':'')+money(sum)
    })
    const realized = ref(null)
    const behavior = ref(null)
    const entry = reactive({
      code:props.initialCode||'', name:'', trade_type:'买入', price:null, quantity:null, trade_time:'',
      commission:0, tax:0, note:'', update_position:true, batch:false, batchUpdate:true, table:'', busy:false,
      preview:null, idempotency_key:'', message:'', ok:false,
    })

    const syncPosition=computed({
      get:()=>entry.batch?entry.batchUpdate:entry.update_position,
      set:value=>{ if(entry.batch)entry.batchUpdate=value; else entry.update_position=value },
    })
    function requestBody(){
      if(entry.batch) return { table:entry.table, rows:null, update_position:entry.batchUpdate }
      return { rows:[{
        code:entry.code, name:entry.name, trade_type:entry.trade_type,
        price:entry.price, quantity:entry.quantity, trade_time:entry.trade_time||null,
        commission:entry.commission||0, tax:entry.tax||0, note:entry.note||null,
      }], table:'', update_position:entry.update_position }
    }

    const includedRows = computed(()=>new Set((entry.preview?.effects||[]).map(x=>x.row)))
    const bodyText = ()=>JSON.stringify(requestBody())
    watch(bodyText, ()=>{
      if(entry.busy&&!entry.preview)return
      entry.message=entry.preview?'成交内容已修改，请重新预览':''
      entry.preview=null
      entry.idempotency_key=''
      entry.ok=false
    }, {flush:'sync'})

    async function previewEntry(){
      if(entry.busy) return
      entry.busy=true; entry.preview=null; entry.message=''; entry.ok=false
      const body=bodyText()
      try{
        if(entry.batch&&!entry.table.trim())throw new Error('请先粘贴成交表')
        const result = await api('/api/portfolio/trade-records/preview',{
          method:'POST',headers:{'Content-Type':'application/json'},body
        })
        if(body!==bodyText())return
        if(result.errors?.length)throw new Error(result.errors.join('；'))
        if(result.status!=='ready'||!result.preview_hash)throw new Error('未能生成有效预览')
        if(!result.prepared){
          entry.message='成交已存在，无需重复录入'
          entry.ok=true
          return
        }
        entry.preview=result
        entry.idempotency_key=(globalThis.crypto&&crypto.randomUUID)?crypto.randomUUID():('trade-'+Date.now()+'-'+Math.random().toString(16).slice(2))
        entry.ok=true; entry.message='预览已生成，尚未写入'
      }catch(e){ entry.message=''+e }
      finally{ entry.busy=false }
    }

    async function confirmEntry(){
      if(entry.busy || !entry.preview) return
      entry.busy=true; entry.message=''; entry.ok=false
      try{
        const body={...requestBody(),preview_hash:entry.preview.preview_hash,confirmed:true}
        const result=await api('/api/portfolio/trade-records',{
          method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':entry.idempotency_key},body:JSON.stringify(body)
        })
        if(!['success','noop'].includes(result.status) || result.failed){
          entry.preview=null
          throw new Error('成交未完整录入，请核对记录并重新预览')
        }
        entry.ok=true
        entry.message=`已录入 ${result.imported||0} 笔，更新持仓 ${result.positions_updated||0} 笔，跳过重复 ${result.skipped_existing||0} 笔`
        entry.preview=null; entry.idempotency_key=''
        if(entry.batch)entry.table=''
        else Object.assign(entry,{price:null,quantity:null,note:'',commission:0,tax:0})
        tradesChanged()
      }catch(e){ entry.message=''+e }
      finally{ entry.busy=false }
    }

    function load(){
      const params = ['days='+f.days]
      const codes=f.code.split(/[,，\s]+/).filter(Boolean)
      if(codes.length) params.push('code='+encodeURIComponent(codes.join(',')))
      if(f.ttype) params.push('ttype='+encodeURIComponent(f.ttype))
      return readRows('/api/portfolio/trade-records?'+params.join('&'))
    }
    function resetFilters(){
      Object.assign(f,{code:'',ttype:'',days:30})
      return load()
    }
    watch(()=>[f.code,f.ttype,f.days],()=>readRows(),{flush:'sync'})
    let revision=0
    async function loadStats(){
      const current=++revision
      realized.value=behavior.value=null
      const [r,b]=await Promise.all([
        api('/api/trades/realized').catch(()=>null),
        api('/api/trades/behavior').catch(()=>null),
      ])
      if(current!==revision)return
      if(r?.count)realized.value=r
      if(b&&!b.error)behavior.value=b
    }

    onTradesChanged(()=>{
      if(entry.preview&&!entry.busy){
        entry.preview=null
        entry.idempotency_key=''
        entry.message='成交记录有更新，请重新预览'
        entry.ok=false
      }
      readRows()
      load()
      loadStats()
    })
    onMounted(()=>{load();loadStats()})
    return { symbolHref, f, rows, busy, err, cols:COLS, sorted, sortHeader, totalPnl, realized, behavior,
      entry, syncPosition, includedRows, previewEntry, confirmEntry, load, resetFilters, fmt, fmt4, money, cls }
  }
}
