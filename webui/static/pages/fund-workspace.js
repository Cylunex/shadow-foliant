import { reactive, computed, watch } from 'vue'
import { api, money, pct, fmt4 } from '../lib.js'

const post = (path, body, method='POST') => api('/api/fund/'+path, {method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
const stateNames = {ready:'已确认',partial:'部分数据',pending_disclosure:'待披露',stale:'已超期',error:'数据异常',pending:'待确认',confirmed:'已确认',cancelled:'已撤销',failed:'失败'}
export default {
  props: {mode:{type:String,default:'overview'}, tradePrefill:Object},
  emits:['refresh','overview'],
  template:`<section>
    <div v-if="s.error" class="err" role="alert">{{s.error}}
      <button v-if="!s.workspace" type="button" class="ghost" @click="reload">重新读取</button>
    </div>
    <div v-if="s.message" class="ok-msg">{{s.message}}</div>
    <div v-if="mode==='overview'" class="card">
      <h3>收益确认进度 <button class="ghost" @click="reload">刷新</button></h3>
      <p v-if="s.workspace?.overview.nav_progress">
        {{s.workspace.overview.nav_progress.closed ? '休市 · 最近交易日' : '交易日'}}
        {{s.workspace.overview.nav_progress.target}} · 净值已更新 {{s.workspace.overview.nav_progress.covered}} / {{s.workspace.overview.total_count}} 只
        <span v-if="s.workspace.overview.nav_progress.summary"> · {{s.workspace.overview.nav_progress.summary}}</span>
        <span v-else-if="s.workspace.overview.nav_progress.pending"> · {{s.workspace.overview.nav_progress.pending}} 只待披露或核验</span>
      </p>
      <p v-if="s.workspace && !s.workspace.overview.nav_progress?.closed">{{s.workspace.overview.as_of}} · 已确认 {{s.workspace.overview.fresh_count}} / {{s.workspace.overview.total_count}} 只 · 已确认部分收益 {{money(s.workspace.overview.confirmed_daily_pnl)}}</p>
      <p v-if="s.workspace?.overview.investor_performance?.status==='ready'">已核验现金流收益 {{money(s.workspace.overview.investor_performance.net_profit)}} · 资金加权年化 {{pct(s.workspace.overview.investor_performance.annualized_irr)}}</p>
      <p class="sub">确认净值、盘中估值与成交净值分别记录。待披露基金不计入当日已确认收益。</p>
      <p v-if="pending.length">有 {{pending.length}} 笔定投待确认，请到“流水与计划”填写实际成交信息。</p>
    <details v-if="s.workspace?.weekly_reviews?.length"><summary>本周资料变化</summary><p v-for="r in s.workspace.weekly_reviews" :key="r.review_key">{{r.code}} · {{r.week}} · {{stateName(r.status)}} · {{r.changes.length}} 项变化</p></details>
    </div>
    <template v-if="mode==='plans'">
      <div class="card"><h3>待确认定投</h3>
        <div v-if="pending.length" class="table-wrap" tabindex="0" aria-label="待确认定投"><table><thead><tr><th>到期日</th><th>基金</th><th>金额</th><th>状态</th><th>操作</th></tr></thead>
        <tbody><tr v-for="r in pending" :key="r.occurrence_id"><td>{{r.scheduled_date}}</td><td>{{r.code}} {{r.name}}</td><td>{{money(r.amount)}}</td><td>{{stateName(r.status)}}</td>
          <td><button :disabled="s.busy" @click="openTrade(r)">填写回执</button><button class="ghost" :disabled="s.busy" @click="cancel(r)">撤销待办</button></td></tr></tbody></table></div>
        <p v-else class="sub">暂无待确认事项。到期提醒不会直接增加真实持仓。</p>
      </div>
      <div class="card">
        <h3>{{s.trade?.occurrence_id?'定投回执':'成交记录'}}</h3>
        <button v-if="!s.trade" type="button" @click="openTrade()">记录实际成交</button>
        <form v-else aria-label="成交回执" @input="clearPreview" @submit.prevent="previewTrade">
          <p v-if="s.trade.occurrence_id">{{s.trade.code}} · {{s.trade.name}} · {{s.trade.scheduled_date}} 期次 · {{s.trade.account}} / {{s.trade.channel}}</p>
          <p v-if="s.trade.occurrence_id" class="sub">计划金额 {{money(s.trade.planned_amount)}} 元。实际金额、日期、净值和份额以成交回执为准。</p>
          <fieldset class="fund-receipt-fields" :disabled="s.busy">
            <div class="row">
              <label v-if="!s.trade.occurrence_id">基金代码<input v-model.trim="s.trade.code" required pattern="[0-9]{6}" inputmode="numeric"/></label>
              <label v-if="!s.trade.occurrence_id">类型<select v-model="s.trade.txn_type"><option>申购</option><option>定投</option><option>赎回</option></select></label>
              <label v-if="s.trade.txn_type!=='赎回'">实际金额（元）<input v-model="s.trade.amount" required type="number" min="0.01" step="0.01"/></label>
              <label>成交净值<input v-model="s.trade.nav" required type="number" min="0.000001" step="0.000001"/></label>
              <label>实际份额<input v-model="s.trade.shares" :required="!!s.trade.occurrence_id||s.trade.txn_type==='赎回'" type="number" min="0.0001" step="0.0001"/></label>
              <label>费用（元）<input v-model="s.trade.fee" type="number" min="0" step="0.01"/></label>
              <label>确认日<input v-model="s.trade.confirmation_date" required type="date"/></label>
              <template v-if="s.trade.occurrence_id">
                <label>申请日<input v-model="s.trade.application_date" required type="date"/></label>
                <label>净值日<input v-model="s.trade.nav_date" required type="date"/></label>
                <label>到账日<input v-model="s.trade.settlement_date" required type="date"/></label>
              </template>
              <label>回执编号（选填）<input v-model.trim="s.trade.external_id" maxlength="96"/></label>
            </div>
            <div v-if="s.trade.occurrence_id" class="row">
              <button v-if="s.trade.scheduled_date" type="button" class="ghost"
                :disabled="s.trade.application_date===s.trade.scheduled_date"
                @click="copyReceiptDate('application_date',s.trade.scheduled_date)">申请日同计划日</button>
              <button type="button" class="ghost"
                :disabled="!s.trade.application_date||s.trade.nav_date===s.trade.application_date"
                @click="copyReceiptDate('nav_date',s.trade.application_date)">净值日同申请日</button>
              <button type="button" class="ghost"
                :disabled="!s.trade.confirmation_date||s.trade.settlement_date===s.trade.confirmation_date"
                @click="copyReceiptDate('settlement_date',s.trade.confirmation_date)">到账日同确认日</button>
            </div>
            <div class="row">
              <button type="submit" :disabled="s.busy">预览成交</button>
              <button type="button" class="ghost" :disabled="s.busy" @click="closeTrade">取消</button>
            </div>
          </fieldset>
        </form>
        <details v-if="!s.trade" @toggle="clearPreview">
          <summary>批量导入成交</summary>
          <textarea v-model="s.rowsText" @input="clearPreview" :disabled="s.busy" rows="8" style="width:100%;box-sizing:border-box" aria-label="成交流水 JSON"></textarea>
          <button type="button" :disabled="s.busy" @click="previewImport">预览导入</button>
        </details>
        <template v-if="s.preview">
          <p>新增 {{s.preview.imported}} 笔，跳过重复 {{s.preview.skipped}} 笔</p>
          <div class="table-wrap"><table><thead><tr><th>账户/渠道</th><th>基金</th><th>确认后份额</th><th>成本</th></tr></thead>
          <tbody><tr v-for="p in s.preview.positions" :key="p.account+p.channel+p.code"><td>{{p.account}} / {{p.channel}}</td><td>{{p.code}}</td><td>{{fmt4(p.shares)}}</td><td>{{money(p.cost)}}</td></tr></tbody></table></div>
          <button type="button" :disabled="s.busy" @click="commit">确认所预览的成交</button>
        </template>
      </div>
      <details class="card"><summary>核对期初余额与历史迁移</summary>
        <p class="sub">仅填写有凭证的期初份额、成本和日期；不会根据当前持仓倒造历史。</p>
        <textarea v-model="s.openingsText" rows="5" style="width:100%" aria-label="期初余额 JSON"></textarea>
        <button @click="migrationPreview">预览迁移</button>
        <template v-if="s.migration"><p>迁移将重建所列基金的持仓投影，保留历史记录与迁移前余额。</p><pre style="white-space:pre-wrap">{{JSON.stringify(s.migration.result.positions,null,2)}}</pre><button @click="migrationCommit">确认所预览的期初余额</button></template>
      </details>
    </template>
    <div v-if="mode==='experiments'" class="card"><h3>已保存的定投实验</h3>
      <p class="sub">每次成功回测保存输入净值、权益事件、预算和费用规则。重放使用保存数据。</p>
      <div v-if="experiments.length" class="table-wrap" tabindex="0" aria-label="保存的定投实验"><table><thead><tr><th>基金</th><th>策略</th><th>区间</th><th>收益</th><th>回撤</th><th></th></tr></thead>
        <tbody><tr v-for="r in experiments" :key="r.experiment_id"><td>{{r.code}}</td><td>{{r.config.strategy}}</td><td>{{r.config.start||'全部'}}～{{r.config.end||'最新'}}</td><td>{{pct(r.result.profit_pct)}}</td><td>{{pct(r.result.max_drawdown)}}</td><td><button @click="replay(r)">重放</button></td></tr></tbody></table></div>
      <p v-else class="sub">暂无实验记录。</p>
      <button v-if="s.workspace?.experiment_cursor" :disabled="s.busy" @click="moreExperiments">加载更多实验</button>
      <p v-if="s.replay?.error">{{s.replay.error}}</p>
      <p v-else-if="s.replay">重放结果：收益 {{money(s.replay.profit)}}，最大回撤 {{pct(s.replay.max_drawdown)}}</p>
    </div>
    <div v-if="mode==='research'" class="card"><h3>基金研究档案</h3>
      <div class="row"><input v-model="s.code" placeholder="六位基金代码" aria-label="研究基金代码"/><button :disabled="s.busy" @click="research(false)">查看档案</button><button class="ghost" :disabled="s.busy" @click="research(true)">更新披露资料</button></div>
      <template v-if="s.research"><h4>{{s.research.profile.name}} · {{s.research.profile.ftype}}</h4>
      <p>{{s.research.score.advice}}</p><p class="sub">资料首次采集：{{s.research.profile.retrieved_at||'未知'}}；披露时间：{{s.research.profile.published_at||'来源未提供'}}。当前观察不能当作历史已知证据。</p>
      <ul><li v-for="r in s.research.artifact.invalidation_conditions" :key="r">复核条件：{{r}}</li></ul>
      <p v-for="c in s.research.profile.changes||[]" :key="c.field">{{c.field}}：{{c.before||'未知'}} → {{c.after}}</p></template>
      <details><summary>补充已核实的产品分类与交易限制</summary><textarea v-model="s.profileText" rows="4" style="width:100%" aria-label="产品字段 JSON"></textarea><button @click="saveProfile">保存已核实字段</button></details>
    </div>
    <div v-if="mode==='portfolio'" class="card"><h3>目标配置与调仓预览</h3>
      <p class="sub">按基金代码填写目标占比（%），优先使用新增现金。费率或持有期未知的调整会列出原因。</p>
      <div class="row"><div><label>可用现金</label><input type="number" min="0" v-model.number="s.cash"/></div></div>
      <table><thead><tr><th>基金代码</th><th>目标占比 %</th><th>申购费 %</th><th>赎回费 %</th><th>已核验事项</th><th></th></tr></thead>
        <tbody><tr v-for="(r,i) in s.allocations" :key="i"><td><input v-model="r.code" placeholder="六位代码" style="width:110px"/></td>
          <td><input type="number" min="0" max="100" v-model.number="r.weight" style="width:90px"/></td>
          <td><input type="number" min="0" step="0.01" v-model.number="r.purchase_fee" style="width:85px"/></td>
          <td><input type="number" min="0" step="0.01" v-model.number="r.redemption_fee" style="width:85px"/></td>
          <td><label><input type="checkbox" v-model="r.status_verified"/>申赎开放</label><label><input type="checkbox" v-model="r.holding_verified"/>赎回持有期</label></td>
          <td><button class="ghost" @click="s.allocations.splice(i,1)">移除</button></td></tr></tbody></table>
      <button class="ghost" @click="s.allocations.push({code:'',weight:null,purchase_fee:null,redemption_fee:null,status_verified:false,holding_verified:false})">添加基金</button>
      <label><input type="checkbox" v-model="s.redemptions"/>包含赎回预览</label>
      <button @click="rebalance(false)">预览</button><button class="ghost" @click="rebalance(true)">保存配置并预览</button>
      <table v-if="s.rebalance"><thead><tr><th>基金</th><th>动作</th><th>目标金额差</th><th>现金预算</th><th>预计费用</th><th>限制</th></tr></thead><tbody>
        <tr v-for="r in s.rebalance.orders" :key="r.code"><td>{{r.code}}</td><td>{{r.action==='subscribe'?'申购':'赎回'}}</td><td>{{money(r.gross_amount)}}</td><td>{{money(r.budgeted_amount)}}</td><td>{{money(r.budgeted_fee??r.fee)}}</td><td>{{r.blockers.join('；')||'可供人工核对'}}</td></tr></tbody></table>
      <p v-if="s.rebalance&&s.rebalance.reason">{{s.rebalance.reason}}</p>
    </div>
  </section>`,
  setup(props,{emit,expose}){
    const s=reactive({workspace:null,initialized:false,error:'',message:'',busy:false,rowsText:'[]',preview:null,previewRows:null,trade:null,
      openingsText:'[]',migration:null,migrationRows:null,code:'',research:null,profileText:'{}',
      cash:0,allocations:[{code:'',weight:null,purchase_fee:null,redemption_fee:null,status_verified:false,holding_verified:false}],redemptions:false,rebalance:null,replay:null})
    const pending=computed(()=>s.workspace?.overview.pending||[])
    const experiments=computed(()=>s.workspace?.experiments||[])
    watch(()=>s.workspace?.overview,overview=>{if(overview)emit('overview',overview)})
    let reloadRequested=false
    async function action(fn){
      if(s.busy)return
      const mode=props.mode
      s.busy=true;s.error='';s.message=''
      try{return await fn()}catch(e){s.error=String(e)}
      finally{
        s.busy=false
        if(mode!==props.mode){s.error='';s.message=''}
        if(reloadRequested){
          reloadRequested=false
          void reload()
        }
      }
    }
    async function reload(){
      if(s.busy){reloadRequested=true;return}
      return action(async()=>{
        s.workspace=await api('/api/fund/workspace')
        if(!s.initialized&&s.workspace.targets?.length){
          const target=s.workspace.targets[0]
          s.cash=target.available_cash
          s.redemptions=target.allow_redemptions
          s.allocations=Object.entries(target.targets).map(([code,weight])=>{
            const fees=target.fee_rules?.[code]
            return {
              code,weight:weight*100,
              purchase_fee:fees?.purchase_rate==null?null:fees.purchase_rate*100,
              redemption_fee:fees?.redemption_rate==null?null:fees.redemption_rate*100,
              status_verified:fees?.subscription_status==='open',
              holding_verified:!!fees?.holding_period_verified,
            }
          })
        }
        s.initialized=true
      })
    }
    function clearPreview(){s.preview=null;s.previewRows=null}
    function copyReceiptDate(field,date){
      s.trade[field]=date
      clearPreview()
    }
    function openTrade(occurrence,prefill){
      clearPreview()
      s.trade={
        code:occurrence?.code||prefill?.code||'',name:occurrence?.name,account:occurrence?.account,channel:occurrence?.channel,
        occurrence_id:occurrence?.occurrence_id,scheduled_date:occurrence?.scheduled_date,planned_amount:occurrence?.amount,
        txn_type:occurrence?'定投':'申购',nav:'',amount:'',shares:'',fee:'0',
        confirmation_date:'',application_date:'',nav_date:'',settlement_date:'',external_id:'',
      }
    }
    function closeTrade(){s.trade=null;clearPreview()}
    function rowsFromTrade(){
      const {scheduled_date,planned_amount,...row}=s.trade
      if(row.txn_type==='赎回')delete row.amount
      return [Object.fromEntries(Object.entries(row).filter(([,value])=>value!==''&&value!=null))]
    }
    async function previewRows(rows){
      clearPreview()
      s.preview=await post('ledger/preview',{rows})
      s.previewRows=JSON.stringify(rows)
    }
    async function previewTrade(){return action(()=>previewRows(rowsFromTrade()))}
    async function previewImport(){return action(()=>previewRows(JSON.parse(s.rowsText)))}
    async function commit(){
      return action(async()=>{
        const rows=s.trade?rowsFromTrade():JSON.parse(s.rowsText)
        if(JSON.stringify(rows)!==s.previewRows)throw Error('流水已修改，请重新预览')
        await post('ledger/commit',{rows,expected_version:s.preview.version})
        closeTrade()
        s.message='成交已确认'
        emit('refresh')
        s.workspace=await api('/api/fund/workspace')
      })
    }
    async function cancel(r){await action(async()=>{await post('occurrences/'+r.occurrence_id+'/status',{status:'cancelled'});s.workspace=await api('/api/fund/workspace')})}
    async function migrationPreview(){await action(async()=>{const rows=JSON.parse(s.openingsText);s.migration=await post('migration/preview',{rows});s.migrationRows=JSON.stringify(rows)})}
    async function migrationCommit(){await action(async()=>{if(JSON.stringify(JSON.parse(s.openingsText))!==s.migrationRows)throw Error('期初余额已修改，请重新预览');await post('migration/commit',{rows:JSON.parse(s.migrationRows),expected_version:s.migration.version});s.migration=null;s.message='期初余额已确认';emit('refresh');reloadRequested=true})}
    async function moreExperiments(){
      await action(async()=>{
        const page=await api('/api/fund/experiments?after='+encodeURIComponent(s.workspace.experiment_cursor))
        s.workspace.experiments.push(...page.items)
        s.workspace.experiment_cursor=page.next_cursor
      })
    }
    async function replay(r){await action(async()=>{s.replay=await post('experiments/'+r.experiment_id+'/replay',{})})}
    async function research(refresh){await action(async()=>{s.research=await api('/api/fund/research/'+encodeURIComponent(s.code)+'?refresh='+refresh)})}
    async function saveProfile(){await action(async()=>{await post('profiles/'+s.code,{fields:JSON.parse(s.profileText)},'PUT');s.message='产品字段已保存，来源标记为人工核实';reloadRequested=true})}
    async function rebalance(save){await action(async()=>{
      const targets={},fee_rules={}
      for(const r of s.allocations){
        if(!r.code)continue
        if(r.weight==null||r.weight==='')throw Error('请填写目标占比')
        if(targets[r.code]!=null)throw Error('同一基金请合并成一行目标配置')
        targets[r.code]=Number(r.weight)/100
        const fees={holding_period_verified:!!r.holding_verified}
        if(r.purchase_fee!=null&&r.purchase_fee!=='')fees.purchase_rate=Number(r.purchase_fee)/100
        if(r.redemption_fee!=null&&r.redemption_fee!=='')fees.redemption_rate=Number(r.redemption_fee)/100
        if(r.status_verified){fees.subscription_status='open';fees.redemption_status='open'}
        fee_rules[r.code]=fees
      }
      s.rebalance=await post(save?'targets':'rebalance-preview',{targets,available_cash:s.cash,fee_rules,allow_redemptions:s.redemptions},save?'PUT':'POST')
    })}

    watch(()=>props.mode,mode=>{
      s.error='';s.message=''
      if(mode&&!s.workspace)void reload()
    },{immediate:true})
    watch(()=>props.tradePrefill,value=>{if(value)openTrade(undefined,value)})
    expose({reload, busy:computed(()=>s.busy)})
    return {s,pending,experiments,money,pct,fmt4,JSON,stateName:v=>stateNames[v]||v,reload,previewTrade,previewImport,commit,openTrade,closeTrade,clearPreview,copyReceiptDate,cancel,migrationPreview,migrationCommit,moreExperiments,replay,research,saveProfile,rebalance}
  }
}
