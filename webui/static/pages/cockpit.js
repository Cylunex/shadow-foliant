import { reactive, computed, onMounted, onUnmounted } from 'vue'
import { api, cls, fmt, symbolHref } from '../lib.js'
import DecisionLoop from './decision-loop.js'

const STATUS_CN = {
  success:'正常', ready:'就绪', degraded:'降级', partial:'部分成功', stale:'已过期',
  error:'失败', failed:'失败', missing:'缺失', running:'运行中', queued:'排队中',
  skipped:'已跳过', interrupted:'已中断', timeout:'超时',
}
const FINAL_BAD = new Set(['error','failed','timeout','interrupted','degraded','partial'])

export default {
  components: {DecisionLoop},
  template: `
  <div>
    <section class="command-hero">
      <div>
        <span class="badge info">AGENT CONTROL CENTER</span>
        <h1 style="margin-top:10px">项目总览</h1>
        <p>查看运行状态、最近一次选股、任务依赖和已部署策略。</p>
      </div>
      <div class="hero-status">
        <span class="status-dot" :class="s.res?.status==='success'&&!s.err?'ready':'offline'"></span>
        <div>
          <strong>{{s.err?'刷新失败':s.res?statusText(s.res.status):'同步中'}}</strong>
          <small>{{s.loadedAt?'上次读取 '+s.loadedAt:'正在读取项目状态'}}</small>
        </div>
        <button class="ghost" :disabled="s.loading" @click="load">{{s.loading?'同步中…':'刷新'}}</button>
      </div>
    </section>

    <div v-if="s.err" class="err" style="margin-top:14px">{{s.err}}</div>
    <div class="stat-grid" style="margin:16px 0">
      <div class="stat-card"><div class="stat-label">持仓标的</div><div class="stat-value">{{d.holding_count??'—'}}</div><div class="stat-note">当前组合</div></div>
      <div class="stat-card"><div class="stat-label">最终优选</div><div class="stat-value">{{d.selection?.data?.final_rows?.length??'—'}}</div><div class="stat-note">{{selectionDate||'尚无快照'}}</div></div>
      <div class="stat-card"><div class="stat-label">活跃推荐</div><div class="stat-value">{{d.active_recommendation_count??'—'}}</div><div class="stat-note">真实盈亏跟踪中</div></div>
      <div class="stat-card"><div class="stat-label">活跃信号</div><div class="stat-value">{{d.active_signal_count??'—'}}</div><div class="stat-note">结构化操作主张</div></div>
      <div class="stat-card"><div class="stat-label">后台任务</div><div class="stat-value">{{d.tasks?.total??'—'}}</div><div class="stat-note">待查 {{d.tasks?.failed_count??'—'}} · 运行 {{d.tasks?runningJobs.length:'—'}}</div></div>
      <div class="stat-card"><div class="stat-label">在线策略</div><div class="stat-value">{{d.strategy_deployment?.base_total??'—'}}</div><div class="stat-note">进化 {{d.strategy_deployment?.evolved_base??0}} · 组合 {{d.strategy_deployment?.composed?.length||0}}</div></div>
    </div>

    <div v-if="warnings.length" class="notice">
      <b>需要留意</b>
      <span v-for="(w,i) in warnings" :key="i" style="margin-left:12px">{{w}}</span>
    </div>

    <section class="card">
      <div class="section-head">
        <div><h2>最终优选 TOP5</h2><p>在完整 TOP15 内按本地确定性指标独立复排；红蓝、问财和妙想只作复核</p></div>
        <span class="badge" :class="selectionStatus==='success'?'success':'warning'">{{selectionDate||'等待选股'}}</span>
      </div>
      <div v-if="finalRows.length" class="pick-grid">
        <article v-for="(r,i) in finalRows" :key="r.code" class="pick-card" @click="openStock(r.code)" style="cursor:pointer">
          <span class="pick-rank">{{i+1}}</span>
          <div class="pick-code">{{r.code}}</div>
          <div class="pick-name">{{r.name||'未命名'}}</div>
          <div class="pick-score">{{fmt(r.final_score)}}<small>优选分</small></div>
          <div class="pick-tags">
            <span class="badge" :class="debateClass(r.debate_verdict)">{{r.debate_verdict||'规则优选'}}</span>
            <span class="pill">{{laneText(r.assigned_lane)}}</span>
          </div>
          <div class="pick-reason">{{r.final_reason||'等待结构化优选依据'}}</div>
        </article>
      </div>
      <div v-else class="empty-state"><div><b>{{d.selection?'暂无最终优选':'选股数据暂缺'}}</b></div></div>
    </section>

    <DecisionLoop />
    <div class="dashboard-grid">
      <section class="card">
        <div class="section-head">
          <div><h2>综合选股 TOP15</h2><p>唯一正式候选集，用于盘中复核、盘后扫描和后验评估</p></div>
          <button class="ghost" @click="go('screen')">进入选股中心</button>
        </div>
        <div v-if="topRows.length" class="table-wrap">
          <table><thead><tr><th>#</th><th>代码 / 名称</th><th>赛道分</th><th>现价</th><th>涨跌</th><th>红蓝参考</th><th>正式赛道</th></tr></thead>
          <tbody><tr v-for="r in topRows" :key="r.code" @click="openStock(r.code)" style="cursor:pointer">
            <td>{{r.rank}}</td><td><b>{{r.code}}</b><span style="margin-left:7px;color:var(--muted)">{{r.name}}</span></td>
            <td>{{fmt(r.score)}}</td><td>{{r.price??'—'}}</td><td :class="cls(r.change_pct)">{{signed(r.change_pct)}}%</td>
            <td><span class="badge" :class="debateClass(r.debate_verdict)">{{r.debate_verdict||'—'}}</span></td>
            <td style="text-align:left">{{laneText(r.assigned_lane)}} · {{r.primary_strategy_name||'本地PIT'}}</td>
          </tr></tbody></table>
        </div>
        <div v-else class="empty-state">暂无 TOP15 结构化产物。</div>
      </section>

      <div class="dashboard-stack">
        <section class="card">
          <div class="section-head"><div><h2>组合动作</h2><p>高仓位模式下缺少判断即保守关闭自动买入</p></div></div>
          <template v-if="d.portfolio_policy">
            <div class="list-item"><span class="status-dot" :class="d.portfolio_policy.fail_closed?'offline':'ready'"></span><div class="list-body"><div class="list-title">{{policyTitle}}</div><div class="list-meta">{{policyReason}}</div></div></div>
            <div class="list-item"><div class="list-body"><div class="list-title">今日判断</div><div class="list-meta">{{d.portfolio_policy.market_action_cn||d.portfolio_policy.action_cn||d.portfolio_policy.market_action||'等待 10:05 组合研判'}}</div></div></div>
          </template>
          <div v-else class="empty-state">尚无组合策略状态。</div>
        </section>
        <section v-if="d.features" class="card">
          <div class="section-head"><div><h2>能力状态</h2><p>只显示是否配置，不回显任何密钥</p></div></div>
          <div class="list-item"><span class="status-dot" :class="d.features?.llm_configured?'ready':'offline'"></span><div class="list-body"><div class="list-title">LLM 路由</div><div class="list-meta">{{d.features?.llm_configured?'已配置':'未配置'}}</div></div></div>
          <div class="list-item"><span class="status-dot" :class="d.features?.notification_configured?'ready':'offline'"></span><div class="list-body"><div class="list-title">通知通道</div><div class="list-meta">{{d.features?.notification_configured?'已配置':'未配置'}}</div></div></div>
          <div class="list-item"><span class="status-dot" :class="d.features?.rag_enabled?'running':'ready'"></span><div class="list-body"><div class="list-title">RAG</div><div class="list-meta">{{d.features?.rag_enabled?'实验性开启':'按项目策略关闭'}}</div></div></div>
        </section>
      </div>
    </div>

    <div class="dashboard-grid" style="margin-top:16px">
      <section class="card">
        <div class="section-head"><div><h2>任务依赖链</h2><p>等待上游任务时不占用执行资源，上游失败后跳过下游任务</p></div><button class="ghost" @click="go('settings')">管理任务</button></div>
        <div v-if="dependencyRows.length" class="flow-map">
          <div v-for="row in dependencyRows" :key="row.key" class="flow-row">
            <div class="flow-node"><span class="status-dot" :class="runDot(row.parent)"></span><b>{{row.parent.cn||row.parent.name}}</b><small>{{statusText(row.parent.status)}}</small></div>
            <div class="flow-arrow">→</div>
            <div class="flow-node"><span class="status-dot" :class="runDot(row.child)"></span><b>{{row.child.cn||row.child.name}}</b><small>{{statusText(row.child.status)}}</small></div>
          </div>
        </div>
        <div v-else class="empty-state">暂无可展示的任务依赖。</div>
      </section>
      <div class="dashboard-stack">
        <section class="card">
          <div class="section-head"><div><h2>当前运行</h2><p>手动队列与定时任务</p></div></div>
          <div v-for="r in runningJobs.slice(0,6)" :key="r.run_id||r.name" class="list-item"><span class="status-dot running"></span><div class="list-body"><div class="list-title">{{r.cn||r.task_name||r.name}}</div><div class="list-meta">{{statusText(r.status)}} · {{r.run_id?r.run_id.slice(0,8):'定时任务'}}</div></div></div>
          <div v-if="d.tasks&&!runningJobs.length" class="empty-state" style="min-height:70px">当前没有运行中的任务。</div>
        </section>
        <section class="card">
          <div class="section-head">
            <div><h2>待处理任务</h2><p v-if="d.tasks">{{d.tasks.failed_count}} 个任务 · {{issues.length}} 组问题</p></div>
            <button class="ghost" @click="go('settings')">运行记录</button>
          </div>
          <details v-for="issue in issues" :key="issue.key" class="task-issue">
            <summary>
              <span class="status-dot" :class="issue.failure?'offline':'pending'"></span>
              <span class="list-body">
                <span class="list-title">{{issue.title}}</span>
                <span class="list-meta">{{issue.day}} · {{issue.runs.length}} 个任务</span>
                <span class="issue-summary">{{issue.summary}}</span>
              </span>
            </summary>
            <div v-for="r in issue.runs" :key="r.name" class="issue-run">
              <div class="list-title">{{r.cn||r.name}} · {{statusText(r.status)}}</div>
              <div class="list-meta">{{r.at}} {{r.summary}}</div>
            </div>
          </details>
          <div v-if="d.tasks&&!issues.length" class="empty-state" style="min-height:70px">最近任务没有异常。</div>
        </section>
      </div>
    </div>

    <div class="row stretch" style="margin-top:16px">
      <section class="card flex1"><div class="section-head"><div><h2>活跃推荐</h2><p>进入真实盈亏跟踪的候选</p></div></div><div v-for="r in d.active_recommendations||[]" :key="r.id" class="list-item"><div class="list-body"><div class="list-title">{{r.symbol}} {{r.name}} <span class="badge" :class="ratingClass(r.rating)">{{r.rating||'—'}}</span></div><div class="list-meta">{{r.source||'未知来源'}}</div></div></div><div v-if="!d.active_recommendations?.length" class="empty-state">暂无活跃推荐。</div></section>
      <section class="card flex1"><div class="section-head"><div><h2>活跃决策信号</h2><p>当前仍有效的结构化动作</p></div></div><div v-for="r in d.active_signals||[]" :key="r.id" class="list-item"><div class="list-body"><div class="list-title">{{r.code}} {{r.name}} <span class="badge" :class="actionClass(r.action)">{{r.action_cn||r.action}}</span></div><div class="list-meta">{{r.source_type||'未知来源'}}</div></div></div><div v-if="!d.active_signals?.length" class="empty-state">暂无活跃信号。</div></section>
    </div>
  </div>`,
  setup(){
    const s=reactive({res:null,loading:false,err:'',loadedAt:''})
    const d=computed(()=>s.res?.data||{})
    const finalRows=computed(()=>d.value.selection?.data?.final_rows||[])
    const topRows=computed(()=>d.value.selection?.data?.rows||[])
    const selectionDate=computed(()=>d.value.selection?.meta?.snapshot_date||'')
    const selectionStatus=computed(()=>d.value.selection?.status||'missing')
    const jobs=computed(()=>d.value.tasks?.catalog||[])
    const issues=computed(()=>d.value.tasks?.issues??(d.value.tasks?.failed_recent||[]).map(r=>({
      key:r.name,title:r.name,day:r.at,summary:r.error||statusText(r.status),runs:[r],
      failure:!['partial','degraded'].includes(r.status),
    })))
    const warnings=computed(()=>[...new Set(s.res?.meta?.warnings||[])].slice(0,5))
    const policyTitle=computed(()=>d.value.portfolio_policy?.fail_closed?'保守买入门已生效':'组合交易门正常')
    const policyReason=computed(()=>d.value.portfolio_policy?.reason||d.value.portfolio_policy?.message||d.value.portfolio_policy?.mode||'等待今日组合判断')
    const dependencyRows=computed(()=>{
      const map=Object.fromEntries(jobs.value.map(j=>[j.name,j])), rows=[]
      jobs.value.forEach(child=>(child.depends_on||[]).forEach(name=>rows.push({key:name+'>'+child.name,parent:map[name]||{name,cn:name},child})))
      return rows.slice(0,8)
    })
    const runningJobs=computed(()=>{
      const manual=d.value.tasks?.running_manual||[]
      const active=new Set(manual.map(r=>r.task_name))
      return manual.concat(jobs.value.filter(j=>!active.has(j.name)&&['queued','running'].includes(j.status)))
    })
    const statusText=v=>STATUS_CN[v]||v||'暂无记录'
    function runDot(job){
      if(!job.status||!job.enabled)return ''
      if(['queued','running'].includes(job.status))return 'running'
      return FINAL_BAD.has(job.status)?'offline':'ready'
    }
    const debateClass=v=>String(v||'').includes('否决')?'danger':String(v||'').includes('谨慎')?'warning':'success'
    const laneText=v=>({core:'PIT核心',satellite:'本地策略',timing:'技术基因组'}[v]||v||'本地')
    const actionClass=v=>['buy','add'].includes(String(v||'').toLowerCase())?'market-buy':['sell','reduce','avoid'].includes(String(v||'').toLowerCase())?'market-sell':'info'
    const ratingClass=v=>String(v||'').includes('买')?'market-buy':String(v||'').includes('卖')?'market-sell':'info'
    const signed=v=>v==null?'—':`${Number(v)>=0?'+':''}${Number(v).toFixed(2)}`
    function go(hash){location.hash=hash}
    function openStock(code){const href=symbolHref('stock',code);if(href)location.hash=href}
    async function load(){
      if(s.loading)return
      s.loading=true;s.err=''
      try{
        s.res=await api('/api/agent/cockpit?compact=false')
        s.loadedAt=new Date().toLocaleTimeString('zh-CN',{hour12:false})
      }catch(e){s.err='总览加载失败：'+e}finally{s.loading=false}
    }
    let timer=null
    onMounted(()=>{load();timer=setInterval(()=>{if(!document.hidden)load()},60000)})
    onUnmounted(()=>{if(timer)clearInterval(timer)})
    return {s,d,finalRows,topRows,selectionDate,selectionStatus,warnings,policyTitle,policyReason,
      dependencyRows,runningJobs,issues,statusText,runDot,debateClass,laneText,actionClass,ratingClass,signed,go,openStock,load,cls,fmt}
  }
}
