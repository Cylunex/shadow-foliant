import { reactive, onMounted, ref, nextTick } from 'vue'
import { api, useSort, latestRead } from '../lib.js'

const SCOLS = [
  { k:'symbol', t:'代码' }, { k:'name', t:'名称' }, { k:'rating', t:'评级' },
  { k:'entry_range', t:'进场区间' },
  { k:'take_profit', t:'止盈' }, { k:'stop_loss', t:'止损' },
  { k:'current_price', t:'现价' },
]
const NCOLS = [
  { k:'symbol', t:'代码' }, { k:'name', t:'名称' }, { k:'type', t:'类型' },
  { k:'message', t:'通知内容' },
  { k:'triggered_at', t:'触发时间' },
]

export default {
  props:{initialCode:String},
  template: `
  <div>
    <div class="h1">👁️ 监测 · 盯盘</div>
    <p class="sub">自选监测股 + 触发条件 + 最近通知。监测服务需常驻运行。</p>
    <div v-if="m.err" class="err" role="alert">{{m.err}}</div>
    <div v-if="m.msg" class="ok-msg" role="status">{{m.msg}}</div>
    <div class="card">
      <h3>新增 / 更新监测</h3>
      <fieldset class="row" :disabled="m.saving||m.removing" style="border:0;margin:0;padding:0;min-width:0">
        <div><label for="monitor-code">代码</label><input ref="codeInput" v-model.trim="form.code" id="monitor-code" inputmode="numeric" placeholder="600519" style="width:105px"/></div>
        <div><label for="monitor-name">名称</label><input v-model="form.name" id="monitor-name" placeholder="可选" style="width:120px"/></div>
        <div><label for="monitor-entry_low">进场低</label><input v-model.number="form.entry_low" id="monitor-entry_low" type="number" step="0.01" style="width:105px"/></div>
        <div><label for="monitor-entry_high">进场高</label><input v-model.number="form.entry_high" id="monitor-entry_high" type="number" step="0.01" style="width:105px"/></div>
        <div><label for="monitor-take_profit">止盈</label><input v-model.number="form.take_profit" id="monitor-take_profit" type="number" step="0.01" style="width:105px"/></div>
        <div><label for="monitor-stop_loss">止损</label><input v-model.number="form.stop_loss" id="monitor-stop_loss" type="number" step="0.01" style="width:105px"/></div>
        <div><label for="monitor-check_interval">检查间隔(分钟)</label><input v-model.number="form.check_interval" id="monitor-check_interval" type="number" min="10" style="width:95px"/></div>
        <label style="display:flex;align-items:center;gap:5px"><input v-model="form.notification_enabled" type="checkbox"/>通知</label>
        <label style="display:flex;align-items:center;gap:5px"><input v-model="form.trading_hours_only" type="checkbox"/>仅交易时段</label>
        <button :disabled="m.saving" @click="save">{{m.saving?'保存中…':'保存监测'}}</button>
      </fieldset>
    </div>
    <div class="card">
      <h3>监测列表<span v-if="stocks.data"> ({{stocks.data.length}})</span></h3>
      <div v-if="stocks.loading" class="loading" role="status">正在读取监测列表…</div>
      <div v-else-if="stocks.err" class="err" role="alert">{{stocks.err}} <button class="ghost" @click="loadStocks">重试</button></div>
      <div v-else-if="stocks.data?.length" class="table-wrap" tabindex="0" aria-label="监测列表"><table><thead><tr><component :is="sortHeaderS" v-for="c in SCOLS" :key="c.k" :column="c.k" :label="c.t"/><th>操作</th></tr></thead>
        <tbody><tr v-for="(r,i) in sortedS" :key="i"><td v-for="c in SCOLS">{{fmtCell(r,c)}}</td>
          <td><button class="ghost" :disabled="m.saving||m.removing" @click="fill(r)">编辑</button>
              <button class="ghost" :disabled="m.saving||m.removing" style="margin-left:8px" @click="remove(r)">{{m.removing===r.symbol?'移除中…':'移除'}}</button></td>
        </tr></tbody></table></div>
      <div v-else class="loading">暂无监测股。</div>
    </div>
    <div class="card">
      <h3>最近通知<span v-if="notifs.data"> ({{notifs.data.length}})</span></h3>
      <div v-if="notifs.loading" class="loading" role="status">正在读取最近通知…</div>
      <div v-else-if="notifs.err" class="err" role="alert">{{notifs.err}} <button class="ghost" @click="loadNotifs">重试</button></div>
      <div v-else-if="notifs.data?.length" class="table-wrap" tabindex="0" aria-label="最近通知"><table><thead><tr><component :is="sortHeaderN" v-for="c in NCOLS" :key="c.k" :column="c.k" :label="c.t"/></tr></thead>
        <tbody><tr v-for="(r,i) in sortedN" :key="i"><td v-for="c in NCOLS">{{fmtCell(r,c)}}</td></tr></tbody></table></div>
      <div v-else class="loading">暂无通知。</div>
    </div>
  </div>`,
  setup(props){
    const m = reactive({ err:'', msg:'', saving:false, removing:null })
    const codeInput=ref()
    const stocks=reactive({data:null}), notifs=reactive({data:null})
    const form = reactive({code:props.initialCode||'',name:'',rating:'持有',entry_low:null,entry_high:null,
      take_profit:null,stop_loss:null,check_interval:60,notification_enabled:true,trading_hours_only:true})
    const { sortHeader:sortHeaderS, sorted:sortedS } = useSort(()=> stocks.data, '', 1)
    const { sortHeader:sortHeaderN, sorted:sortedN } = useSort(()=> notifs.data, '', 1)

    function fmtCell(r, c){
      let v = r[c.k]
      if(v == null) return '—'
      // entry_range 格式化
      if(c.k==='entry_range' && v && typeof v==='object') return (v.min??v.low??'?')+' ~ '+(v.max??v.high??'?')
      // 时间格式化
      if(c.k==='triggered_at' && typeof v==='string') return v.slice(0,19).replace('T',' ')
      return typeof v==='object' ? JSON.stringify(v) : ''+v
    }

    const readStocks=latestRead(stocks), readNotifs=latestRead(notifs)
    const loadStocks=()=>readStocks('/api/monitor/stocks')
    const loadNotifs=()=>readNotifs('/api/monitor/notifications')
    function load(){
      readStocks(); readNotifs()
      void loadStocks(); void loadNotifs()
    }
    function fill(r){
      m.err=''; m.msg=''
      form.code=r.symbol;form.name=r.name||'';form.rating=r.rating||'持有'
      form.entry_low=r.entry_range?.min??r.entry_range?.low??null
      form.entry_high=r.entry_range?.max??r.entry_range?.high??null
      form.take_profit=r.take_profit??null;form.stop_loss=r.stop_loss??null
      form.check_interval=r.check_interval||60
      form.notification_enabled=r.notification_enabled!==false
      form.trading_hours_only=r.trading_hours_only!==false
      nextTick(()=>codeInput.value?.focus())
    }
    async function save(){
      if(m.saving||m.removing)return
      m.err='';m.msg=''
      if(!/^\d{6}$/.test(form.code||'')){m.err='请输入6位股票代码';return}
      if(form.entry_low==null||form.entry_low===''||form.entry_high==null||form.entry_high===''){m.err='请填写进场区间';return}
      m.saving=true
      try{
        const payload={...form,
          take_profit:form.take_profit===''?null:form.take_profit,
          stop_loss:form.stop_loss===''?null:form.stop_loss,
          dry_run:false}
        const r=await api('/api/monitor/stocks',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify(payload)})
        if(!r.ok) throw new Error(r.meta?.warnings?.join('；')||'保存失败')
        m.msg=payload.code+' 监测条件已保存'; load()
      }catch(e){m.err=''+e}finally{m.saving=false}
    }
    async function remove(r){
      if(m.saving||m.removing)return
      if(!confirm(`确认移除 ${r.symbol} ${r.name||''} 的监测？`)) return
      m.err='';m.msg='';m.removing=r.symbol
      try{
        const res=await api('/api/monitor/stocks/'+r.symbol,{method:'DELETE'})
        if(!res.ok||!res.data?.removed) throw new Error(res.meta?.warnings?.join('；')||'删除失败')
        m.msg='已移除 '+r.symbol+' 的监测';load()
      }catch(e){m.err=''+e}finally{m.removing=null}
    }
    onMounted(load)
    return { m, form, codeInput, stocks, notifs, loadStocks, loadNotifs, SCOLS, NCOLS, sortedS, sortHeaderS, sortedN, sortHeaderN,
      fmtCell, fill, save, remove }
  }
}
