import { reactive, computed, onMounted } from 'vue'
import { api, symbolHref } from '../lib.js'

const TAG = { sell: '🟢清仓', reduce: '🟠减仓', hold: '⚪持有' }
const CATCLS = { '割肉止损': 'green', '止盈锁定': 'red', '破位减仓': 'green', '死钱调出': 'green', '健康保留': '' }

export default {
  template: `
  <div>
    <div class="h1">🧹 清仓决策助手</div>
    <p class="sub">买太多、不知道什么时候清?这里给每只持仓打"清仓紧迫分"排序,持仓过度分散给瘦身目标。
       割肉止损/止盈锁定/破位减仓/死钱调出 综合判断。清仓建议会进决策信号后验(可回看准不准)。</p>
    <div class="card">
      <form class="row" style="gap:12px;align-items:flex-end" @submit.prevent="analyze">
        <div><label for="exit-target">目标持仓数</label><input id="exit-target" type="number" min="1" step="1" required v-model.number="s.target" :disabled="s.loading||s.reading" style="width:80px"/></div>
        <button :disabled="s.loading||s.reading">{{s.loading?'分析中…':s.d?'重新分析':'分析持仓'}}</button>
        <span class="sub" v-if="s.d?.ok">持仓 {{s.d.n_holdings}} 只 · 目标 {{s.d.target}} <b v-if="s.d.over_diversified" class="amber">· 过度分散</b></span>
      </form>
      <p v-if="s.d?.analyzed_at" class="sub">最近分析于 {{analyzedAt}}</p>
      <p v-else-if="s.reading" class="sub" role="status">正在读取最近分析…</p>
      <p v-else-if="!s.d && !s.err && !s.loading" class="sub">暂无分析结果。</p>
    </div>
    <div v-if="s.err" class="err">{{s.err}}</div>

    <div v-if="s.d && s.d.text" class="card" style="margin-top:12px">
      <!-- AI 瘦身策略 -->
      <div v-if="s.d.ai_strategy" style="background:var(--bg2,#111);border-left:3px solid var(--accent,#4a9);padding:10px 14px;border-radius:6px;margin-bottom:14px">
        <div style="font-weight:600;margin-bottom:6px">🧠 AI 瘦身策略</div>
        <div style="white-space:pre-wrap;color:var(--muted);font:13px/1.7 inherit">{{s.d.ai_strategy}}</div>
      </div>
      <!-- 清仓清单 -->
      <div v-if="s.d.items?.length" class="table-wrap" tabindex="0" aria-label="持仓分析清单"><table style="width:100%;font-size:13px">
        <thead><tr style="color:var(--muted)">
          <th align=left>动作</th><th align=left>代码/名称</th><th align=center>归类</th>
          <th align=right>紧迫分</th><th align=right>浮盈亏</th><th align=right>持有天</th><th align=left>理由</th>
        </tr></thead>
        <tbody>
          <tr v-for="it in s.d.items" :key="it.code" style="border-bottom:1px solid var(--bdr)"
              :style="{opacity: it.action==='hold'?0.55:1}">
            <td><b>{{TAG[it.action]}}</b></td>
            <td><a class="link" :href="symbolHref('stock',it.code)">{{it.code}}</a> {{it.name}}</td>
            <td align=center :class="CATCLS[it.category]||''">{{it.category}}</td>
            <td align=right><b :style="{color: it.exit_score>=55?'#e05050':(it.exit_score>=40?'#e0a030':'inherit')}">{{it.exit_score}}</b></td>
            <td align=right :class="it.pnl>0?'red':(it.pnl<0?'green':'')">{{it.pnl!=null?(it.pnl>0?'+':'')+it.pnl.toFixed(1)+'%':'—'}}</td>
            <td align=right>{{it.holding_days??'—'}}</td>
            <td style="max-width:300px;color:var(--muted)">{{it.reason}}</td>
          </tr>
        </tbody>
      </table></div>
    </div>
    <div v-else-if="s.d && !s.d.ok" class="sub" style="margin-top:12px">{{s.d.summary||'无数据'}}</div>
  </div>`,
  setup(){
    const s = reactive({ target: 10, d: null, reading: true, loading: false, err: '' })
    const analyzedAt = computed(() => s.d?.analyzed_at ? new Date(s.d.analyzed_at).toLocaleString('zh-CN') : '')
    function showSnapshot(snapshot){
      s.d = snapshot
      if(snapshot?.target) s.target = snapshot.target
    }
    async function loadLatest(){
      try{
        showSnapshot(await api('/api/portfolio/exit-advice'))
      }catch(e){ s.err = '' + e }finally{ s.reading = false }
    }
    async function analyze(){
      if(s.loading || s.reading) return
      s.loading = true; s.err = ''
      try{
        showSnapshot(await api('/api/portfolio/exit-advice?target=' + s.target, {method:'POST'}))
      }catch(e){ s.err = '' + e }finally{ s.loading = false }
    }
    onMounted(loadLatest)
    return { symbolHref, s, analyzedAt, TAG, CATCLS, analyze }
  }
}
