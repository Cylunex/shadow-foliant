import { computed, ref, watch } from 'vue'
import { cls, fmt } from './lib.js'

const labels = {
  target_pending:'调仓待处理', original_session_required:'待回放原交易日',
  execution_evidence:'缺成交依据', earlier_close_required:'待补前序净值',
  close_valuation:'缺收盘估值', unknown:'原因待核实', clear:'无结算阻塞',
}
const names = {
  fusion:'融合 TOP15', top5:'最终 TOP5', 'source:formal':'正式 TOP15',
  'source:independent':'独立研究', 'source:wencai':'问财',
  'stratum:score:high':'高分组', 'stratum:score:medium':'中分组', 'stratum:score:low':'低分组',
  pit_only:'纯 PIT', without_satellite:'去本地五策略', without_timing:'去技术基因组', low_turnover:'低换手',
}
function name(key) {
  if (Object.hasOwn(names,key)) return names[key]
  const [type,group,arm]=key.split(':')
  if (type==='policyarm' && arm) {
    const title=({hold:'维持',incumbent:'现行',proposed:'候选'})[arm]||arm
    return '策略对比 · '+title+' · '+group.slice(0,8)
  }
  const prefix={'stratum:industry:':'行业 · ','stratum:market_regime:':'市场状态 · ','strategy:':'策略 · ','rerun:':'重算 · '}
  for (const [start,label] of Object.entries(prefix)) {
    if (key.startsWith(start)) return label+(names[key.slice(start.length)]||key.slice(start.length))
  }
  return key
}
const fieldNames = {
  close:'收盘价', open:'开盘价', previous_close:'前收盘价', volume:'成交量',
  limit_up:'涨停价', limit_down:'跌停价', corporate_action:'权益事件', execution_fact:'成交依据',
  execution_rules:'交易规则', suspension_status:'停牌状态', adjustment:'复权口径', trade_date:'交易日',
}
const stage = book => book.blocker ? book.blocker.stage||'unknown' : 'clear'
const pageSize = 8

export default {
  props: {books:Array, orders:Array, status:Function},
  template: `
  <section class="settlement" aria-label="模拟组合结算">
    <template v-if="books.length">
      <div class="section-head">
        <div><h2>模拟组合结算</h2>
          <p>{{books.length}} 个组合 · {{waiting.length}} 个待结算<span v-if="oldest"> · 最早待处理日 {{oldest}}</span></p>
        </div>
        <select aria-label="筛选结算状态" v-model="filter">
          <option value="all">全部组合 ({{books.length}})</option>
          <option value="waiting">待结算 ({{waiting.length}})</option>
          <option v-for="(count,key) in counts" :key="key" :value="key">{{labels[key]||key}} ({{count}})</option>
        </select>
      </div>
      <div class="settlement-books">
        <article v-for="r in visible" :key="r.baseline" class="settlement-book">
          <div class="settlement-title"><b :title="r.baseline">{{name(r.baseline)}}</b>
            <span class="badge" :class="r.blocker?'warning':'info'">{{labels[stage(r)]||stage(r)}}</span>
          </div>
          <div class="list-meta" v-if="r.blocker">待处理日 {{r.blocker.trade_date||'待确认'}} · 到期调仓 {{r.pending_targets?.due??'—'}} 项</div>
          <div class="list-meta" v-else>最近记账 {{r.latest?.trade_date||'—'}} · 最近核验 {{r.period_performance?.latest_verified_date||'—'}}</div>
          <div class="settlement-values">
            <span>本月扣费后收益 <b :class="cls(r.period_performance?.net_return_pct)">{{percent(r.period_performance?.net_return_pct)}}</b></span>
            <span>最大回撤 <b>{{percent(r.period_performance?.max_drawdown_pct)}}</b></span>
          </div>
          <details v-if="r.blocker?.missing"><summary>查看缺失字段</summary>
            <div v-for="(fields,symbol) in r.blocker.missing" :key="symbol">{{symbol}} · {{fields.map(k=>fieldNames[k]||k).join('、')}}</div>
          </details>
        </article>
      </div>
      <div class="settlement-pager" v-if="pageCount>1">
        <button class="ghost" :disabled="page===1" @click="page--">上一页</button>
        <span aria-live="polite">{{page}} / {{pageCount}}</span>
        <button class="ghost" :disabled="page===pageCount" @click="page++">下一页</button>
      </div>
      <p v-if="!visible.length" class="sub">没有符合条件的组合。</p>
    </template>
    <details v-if="orders.length" class="settlement-orders">
      <summary>独立批次模拟订单 · {{orders.length}} 组记录</summary>
      <div class="table-wrap"><table>
        <thead><tr><th>模拟组</th><th>执行状态</th><th>数量</th></tr></thead>
        <tbody><tr v-for="r in orders" :key="r.baseline+':'+r.state"><td>{{name(r.baseline)}}</td><td>{{status(r.state)}}</td><td>{{r.count}}</td></tr></tbody>
      </table></div>
    </details>
    <div v-else-if="!books.length" class="empty-state">暂无模拟账本。</div>
  </section>`,
  setup(props) {
    const filter=ref('all'), page=ref(1)
    const waiting=computed(()=>props.books.filter(r=>r.blocker))
    const oldest=computed(()=>waiting.value.map(r=>r.blocker.trade_date).filter(Boolean).sort()[0])
    const counts=computed(()=>{
      const map=Object.create(null)
      for(const book of props.books) map[stage(book)]=(map[stage(book)]||0)+1
      return map
    })
    const filtered=computed(()=>{
      if(filter.value==='all')return props.books
      if(filter.value==='waiting')return waiting.value
      return props.books.filter(r=>stage(r)===filter.value)
    })
    const pageCount=computed(()=>Math.ceil(filtered.value.length/pageSize))
    const visible=computed(()=>filtered.value.slice((page.value-1)*pageSize,page.value*pageSize))
    watch(filter,()=>{page.value=1})
    watch(counts,values=>{
      if(!['all','waiting'].includes(filter.value)&&!values[filter.value])filter.value='all'
      page.value=Math.min(page.value,Math.max(1,pageCount.value))
    })
    return {filter,page,pageCount,visible,counts,waiting,oldest,stage,labels,fieldNames,cls,
      name,percent:v=>v==null?'不可核验':fmt(v)+'%'}
  }
}
