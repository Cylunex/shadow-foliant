import { reactive, computed, onMounted, watch } from 'vue'
import { latestRead, cell, cls, useSort } from '../lib.js'

// 列定义(中文表头 + 取值键)
const COLS = [
  { k:'code', t:'代码' }, { k:'name', t:'转债' },
  { k:'price', t:'现价' }, { k:'change_pct', t:'涨跌幅', color:true },
  { k:'premium_pct', t:'溢价率%' }, { k:'double_low', t:'双低' },
  { k:'conv_value', t:'转股价值' }, { k:'rating', t:'评级' },
  { k:'remain_scale_yi', t:'剩余规模(亿)' }, { k:'remain_years', t:'剩余年限' },
  { k:'ytm_pct', t:'到期收益%' }, { k:'stock_name', t:'正股' },
]

export default {
  template: `
  <div>
    <div class="h1">💎 可转债 · 双低</div>
    <p class="sub">双低 = 现价 + 转股溢价率(越低越好,兼顾债底保护 + 跟涨弹性)。按双低升序排行;护栏:价≤上限、溢价≤上限、规模≥1亿、评级≥下限。点表头可排序。</p>
    <div class="card" style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-end">
      <label>双低 TopN <input type="number" v-model.number="f.top_n" style="width:70px"></label>
      <label>现价上限 <input type="number" v-model.number="f.max_price" style="width:80px"></label>
      <label>溢价率上限% <input type="number" v-model.number="f.max_premium" style="width:80px"></label>
      <label>评级下限
        <select v-model="f.min_rating">
          <option value="AAA">AAA</option><option value="AA+">AA+</option>
          <option value="AA">AA</option><option value="AA-">AA-</option>
          <option value="A+">A+</option><option value="">不限</option>
        </select>
      </label>
      <button @click="load(true)" :disabled="m.loading">{{m.loading?'加载中…':'🔄 刷新'}}</button>
    </div>

    <div v-if="m.summary" class="card" style="display:flex;gap:28px;flex-wrap:wrap">
      <div><div class="sub">全市场只数</div><div style="font-size:20px;font-weight:600">{{m.summary.count}}</div></div>
      <div><div class="sub">中位现价</div><div style="font-size:20px;font-weight:600">{{m.summary.median_price}}</div></div>
      <div><div class="sub">中位双低</div><div style="font-size:20px;font-weight:600">{{m.summary.median_double_low}}</div></div>
      <div><div class="sub">中位溢价率</div><div style="font-size:20px;font-weight:600">{{m.summary.median_premium_pct}}%</div></div>
    </div>

    <div v-if="m.err" class="err" role="alert">{{m.err}} <button class="ghost" @click="load(true)">重试</button></div>
    <div class="card">
      <div v-if="m.loading" class="loading">加载中…</div>
      <div v-else-if="rows.length" class="table-wrap" tabindex="0" aria-label="可转债排行"><table><thead><tr>
        <component :is="sortHeader" v-for="c in cols" :key="c.k" :column="c.k" :label="c.t"/>
      </tr></thead><tbody>
        <tr v-for="(r,i) in sorted" :key="i">
          <td v-for="c in cols" :key="c.k" :class="c.color?cls(r[c.k]):''">{{cell(r[c.k])}}</td>
        </tr>
      </tbody></table></div>
      <div v-else-if="!m.err" class="loading">{{m.picks?'当前条件没有匹配的可转债。':'筛选条件已改变，请点击刷新。'}}</div>
    </div>
  </div>`,
  setup(){
    const m = reactive({ picks:[], summary:null, err:'', loading:false })
    const f = reactive({ top_n:30, max_price:135, max_premium:40, min_rating:'A+' })
    const rows = computed(()=> Array.isArray(m.picks)?m.picks:[])
    const cols = COLS
    const { sortHeader, sorted } = useSort(()=> rows.value, 'double_low', 1)
    const read=latestRead(m,{picks:null,summary:null},r=>({picks:r.picks||[],summary:r.summary||null}))
    watch(f,()=>read(),{flush:'sync'})
    function load(refresh){
      const q = `?top_n=${f.top_n}&max_price=${f.max_price}&max_premium=${f.max_premium}&min_rating=${encodeURIComponent(f.min_rating)}${refresh?'&refresh=1':''}`
      return read('/api/convertible/screen'+q)
    }
    onMounted(()=> load(false))
    return { m, f, rows, cols, sorted, sortHeader, load, cell, cls }
  }
}
