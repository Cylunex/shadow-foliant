import { reactive, ref, computed, watch, onMounted } from 'vue'
import { api, latestRead, fmt, fmt4, pct, money, cls, lineChart, useSort, symbolHref } from '../lib.js'

import FundWorkspace from './fund-workspace.js'

const HCOLS = [
  { k:'code', t:'代码' }, { k:'name', t:'名称' }, { k:'shares', t:'份额' },
  { k:'cost_nav', t:'成本净值' }, { k:'est_nav', t:'确认净值' }, { k:'mv', t:'市值' },
  { k:'pnl', t:'浮盈' }, { k:'pnl_pct', t:'浮盈%' },
  { k:'daily_return', t:'日涨跌' }, { k:'today_pnl', t:'日收益' },
]

export default {
  props:{initialCode:String},
  components:{FundWorkspace},
  template: `
  <div>
    <div class="h1">🏦 基金定投</div>
    <p class="sub">我的持有 / 单只查询评分 / 定投回测 / 定投计划。场外开放式基金为主。</p>
    <div class="tabs">
      <button type="button" class="tab" :aria-pressed="tab==='mine'" :class="{active:tab==='mine'}" @click="tab='mine'">总览</button>
      <button type="button" class="tab" :aria-pressed="tab==='query'" :class="{active:tab==='query'}" @click="tab='query'">定投实验</button>
      <button type="button" class="tab" :aria-pressed="['screen','val','cmp'].includes(tab)" :class="{active:['screen','val','cmp'].includes(tab)}" @click="tab='screen'">选基研究</button>
      <button type="button" class="tab" :aria-pressed="tab==='plans'" :class="{active:tab==='plans'}" @click="tab='plans'">流水与计划</button>
      <button type="button" class="tab" :aria-pressed="tab==='diag'" :class="{active:tab==='diag'}" @click="tab='diag'; loadDiag()">组合</button>
    </div>

    <FundWorkspace v-show="workspaceMode" ref="fundWorkspace" :mode="workspaceMode" :trade-prefill="tradePrefill" @overview="acceptOverview" @refresh="loadTransactions"/>
    <div class="row" v-if="['screen','val','cmp'].includes(tab)"><button class="ghost" @click="tab='screen'">同类筛选</button><button class="ghost" @click="tab='val'">指数估值</button><button class="ghost" @click="tab='cmp'">基金对比</button></div>
    <!-- ============ 我的基金 ============ -->
    <div v-if="tab==='mine'">
      <div v-if="m.err" class="err">{{m.err}}</div>
      <p v-if="m.overview && m.overview.valuation_count<m.overview.total_count" class="notice">
        已估值 {{m.overview.valuation_count}} / {{m.overview.total_count}} 只，待补净值或对应日期的汇率。
        <span v-for="(v,c) in m.overview.currency_subtotals" :key="c">{{c}} {{money(v)}} </span>
      </p>
      <div class="row stretch">
        <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">基金总市值（人民币）</div>
          <div style="font-size:24px;font-weight:700">{{money(totalMv)}}</div></div>
        <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">总成本</div>
          <div style="font-size:24px;font-weight:700">{{money(totalCost)}}</div></div>
        <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">已估值部分浮盈</div>
          <div style="font-size:24px;font-weight:700" :class="cls(totalPnlPct)">{{money(totalPnl)}} ({{pct(totalPnlPct)}})</div></div>
        <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">今日已确认部分收益</div>
          <div style="font-size:24px;font-weight:700" :class="cls(todayPnl)">{{money(todayPnl)}}</div></div>
      </div>
      <div class="card">
        <h3>持有基金 <span style="color:var(--muted);font-weight:400;font-size:12px">(净值读库,秒开;成交确认后更新账本)</span>
          <button class="ghost" style="float:right;margin-left:8px" :disabled="fundWorkspace?.busy||m.navBusy" @click="loadMine">↻ 刷新</button>
          <button class="ghost" style="float:right" :disabled="fundWorkspace?.busy||m.navBusy" @click="navRefresh" title="抓最新净值入库(每日收盘后跑一次即可)">{{m.navBusy?'更新净值中…':'⟳ 更新净值'}}</button></h3>
        <div v-if="m.holdings&&m.holdings.length" class="table-wrap" tabindex="0" aria-label="基金持有明细"><table>
          <thead><tr><component :is="sortHeader" v-for="c in hcols" :key="c.k" :column="c.k" :label="c.t"/><th></th></tr></thead>
          <tbody><tr v-for="h in sortedHoldings" :key="h.code">
            <td><a class="link" :href="symbolHref('fund',h.code)">{{h.code}}</a></td><td>{{h.name||'—'}}</td><td>{{fmt(h.shares)}}</td>
            <td>{{fmt4(h.cost_nav)}}</td><td>{{fmt4(h.est_nav)}}<span v-if="h.nav_date" style="color:var(--muted);font-size:11px"> {{h.nav_date.slice(5)}}</span><div v-if="h.nav_note" class="sub">{{h.nav_note}}</div></td>
            <td>{{money(h.mv)}} {{h.currency||'CNY'}}</td><td :class="cls(h.pnl_pct)">{{money(h.pnl)}}</td><td :class="cls(h.pnl_pct)">{{pct(h.pnl_pct)}}</td>
            <td :class="cls(h.daily_return)">{{h.daily_return!=null ? pct(h.daily_return/100) : '—'}}</td><td :class="cls(h.today_pnl)">{{h.today_pnl!=null ? money(h.today_pnl) : '—'}}</td>
            <td><button type="button" class="ghost" :disabled="m.removing" @click="del(h)">移除</button></td>
          </tr></tbody>
        </table></div>
        <div v-else-if="m.holdings" class="loading">暂无持有。到“流水与计划”录入实际成交回执。</div>
      </div>


    </div>

    <!-- ============ 查询 · 回测 ============ -->
    <div v-if="tab==='query'">
      <form class="card row" @submit.prevent="search">
        <div><label for="fund-code">基金代码</label><input id="fund-code" v-model.trim="f.code" inputmode="numeric" enterkeyhint="search" placeholder="如 110011"/></div>
        <button type="submit" :disabled="f.loading&&f.code===f.loadedCode">{{f.loading&&f.code===f.loadedCode?'加载中…':'查询'}}</button>
      </form>
      <div v-if="f.err" class="err">{{f.err}}</div>
      <div v-if="f.info" class="card">
        <h3>{{f.info.name}} ({{f.loadedCode}}) <span class="pill">{{f.info.type}}</span>
          <button class="ghost" style="float:right" @click="useForTxn">用此基金记一笔</button></h3>
        <div class="metrics">
          <div class="metric"><div class="k">最新净值</div><div class="v">{{f.info.latest?fmt4(f.info.latest.unit_nav):'—'}}</div></div>
          <div class="metric" v-if="f.info.realtime"><div class="k">盘中估算</div><div class="v" :class="cls(f.info.realtime.gszzl)">{{fmt4(f.info.realtime.gsz)}}</div></div>
          <div class="metric" v-if="f.info.realtime"><div class="k">估算涨跌</div><div class="v" :class="cls(f.info.realtime.gszzl)">{{pct((f.info.realtime.gszzl||0)/100)}}</div></div>
          <div class="metric" v-if="f.score&&f.score.score!=null"><div class="k">综合评分</div><div class="v"><span class="grade">{{f.score.grade}}</span> {{f.score.score}}</div></div>
        </div>
        <div v-if="f.score&&f.score.advice" style="margin-top:12px;color:var(--muted)">{{f.score.advice}}</div>
      </div>
      <div v-if="f.info" class="card">
        <h3>📋 基金档案 <span v-if="ex.loading" class="sub">加载中…</span></h3>
        <div v-if="ex.data">
          <div class="metrics">
            <div class="metric" v-if="ex.data.rating&&ex.data.rating.基金经理"><div class="k">基金经理</div><div class="v">{{ex.data.rating.基金经理}}</div></div>
            <div class="metric" v-if="ex.data.rating&&ex.data.rating.基金公司"><div class="k">基金公司</div><div class="v">{{ex.data.rating.基金公司}}</div></div>
            <div class="metric" v-if="basicOf('最新规模')"><div class="k">规模</div><div class="v">{{basicOf('最新规模')}}</div></div>
            <div class="metric" v-if="basicOf('成立时间')"><div class="k">成立</div><div class="v">{{basicOf('成立时间')}}</div></div>
            <div class="metric" v-if="ex.data.rating&&ex.data.rating.晨星评级"><div class="k">晨星评级</div><div class="v" style="color:#e0a030">{{stars(ex.data.rating.晨星评级)}}</div></div>
            <div class="metric" v-if="ex.data.rating&&ex.data.rating.手续费!=null"><div class="k">手续费</div><div class="v">{{feeFmt(ex.data.rating.手续费)}}</div></div>
          </div>
          <div v-if="thList.length" style="margin-top:12px">
            <b>前十大重仓股</b> <span class="sub">{{(ex.data.top_holdings&&ex.data.top_holdings.quarter)||''}}</span>
            <table style="margin-top:6px"><thead><tr><th>代码</th><th>名称</th><th>占净值</th><th>持仓市值</th></tr></thead>
              <tbody><tr v-for="h in thList" :key="h.code">
                <td><a class="link" :href="symbolHref('stock',h.code)">{{h.code}}</a></td><td>{{h.name}}</td><td>{{h.pct!=null?h.pct+'%':'—'}}</td><td>{{h.mv!=null?money(h.mv):'—'}}</td>
              </tr></tbody></table>
          </div>
          <div v-if="basicOf('投资目标')" class="sub" style="margin-top:10px;line-height:1.6">🎯 {{basicOf('投资目标')}}</div>
        </div>
        <div v-else-if="!ex.loading" class="loading">无档案数据(或数据源暂不可用)。</div>
      </div>
      <div v-if="f.info" class="card">
        <h3>🤖 AI 研判面板 <span style="color:var(--muted);font-weight:400;font-size:12px">业绩/风险/定投适配 多角色</span>
          <button class="ghost" style="float:right" :disabled="ap.loading" @click="loadPanel">{{ap.loading?'研判中…':'生成'}}</button></h3>
        <div v-if="ap.err" class="err">{{ap.err}}</div>
        <div v-if="ap.data">
          <div v-for="(op,role) in ap.data.roles" :key="role" style="padding:9px 0;border-bottom:1px solid var(--line)">
            <b>{{role}}</b><div style="color:var(--muted);margin-top:4px;font-size:13px;white-space:pre-wrap;line-height:1.6">{{op}}</div>
          </div>
          <div v-if="ap.data.synthesis" style="margin-top:10px;padding:11px;background:var(--panel2);border-radius:9px">
            <b style="color:var(--accent)">综合结论</b><div style="margin-top:4px;white-space:pre-wrap;line-height:1.6">{{ap.data.synthesis}}</div>
          </div>
        </div>
      </div>
      <div v-if="f.info" class="card"><h3>单位净值走势</h3><div ref="navc" v-chart class="chart"></div></div>
      <div v-if="f.info" class="card">
        <h3>定投回测</h3>
        <div class="row" style="flex-wrap:wrap">
          <div><label>每期金额</label><input type="number" v-model.number="d.amount" style="width:100px"/></div>
          <div><label>周期</label><select v-model="d.period"><option value="monthly">每月</option><option value="weekly">每周</option><option value="biweekly">每两周</option><option value="daily">每日</option></select></div>
          <div v-if="d.period==='monthly'"><label>扣款日</label><input type="number" min="1" max="28" v-model.number="d.day" style="width:70px"/></div>
          <div><label>策略</label><select v-model="d.strategy"><option value="normal">普通定额</option><option value="price_position">价格位置</option><option value="value_avg">价值平均</option></select></div>
          <button :disabled="d.loading" @click="runDca">{{d.loading?'回测中…':'回测'}}</button>
          <button class="ghost" :disabled="d.cmpLoading" @click="runDcaCompare" title="同周期下跑三种策略对比">{{d.cmpLoading?'对比中…':'三策略对比'}}</button>
        </div>
        <div v-if="d.cmp&&d.cmp.length" style="margin-top:12px">
          <b>三策略对比</b> <span class="sub">(每期{{money(d.amount)}}·{{periodCn(d.period)}})</span>
          <table style="margin-top:6px"><thead><tr><th>策略</th><th>累计投入</th><th>期末市值</th><th>收益率</th><th>年化IRR</th><th>最大回撤</th><th>vs一次性</th></tr></thead>
            <tbody><tr v-for="r in d.cmp" :key="r.strategy">
              <td><b>{{stratCn(r.strategy)}}</b></td>
              <td v-if="r.error" colspan="6" class="sub">{{r.error}}</td>
              <template v-else>
                <td>{{money(r.total_invested)}}</td><td :class="cls(r.profit_pct)">{{money(r.final_value)}}</td>
                <td :class="cls(r.profit_pct)">{{pct(r.profit_pct)}}</td><td :class="cls(r.annualized_irr)">{{pct(r.annualized_irr)}}</td>
                <td class="green">{{pct(-(r.max_drawdown||0))}}</td>
                <td><span :class="r.dca_beats_lump?'red':''">{{r.dca_beats_lump?'✅跑赢':'—'}}</span></td>
              </template>
            </tr></tbody></table>
        </div>
        <div v-if="d.res&&!d.res.error" style="margin-top:16px">
          <div class="metrics">
            <div class="metric"><div class="k">累计投入</div><div class="v">{{money(d.res.total_invested)}}</div></div>
            <div class="metric"><div class="k">期末市值</div><div class="v" :class="cls(d.res.profit_pct)">{{money(d.res.final_value)}}</div></div>
            <div class="metric"><div class="k">收益率</div><div class="v" :class="cls(d.res.profit_pct)">{{pct(d.res.profit_pct)}}</div></div>
            <div class="metric"><div class="k">年化IRR</div><div class="v" :class="cls(d.res.annualized_irr)">{{pct(d.res.annualized_irr)}}</div></div>
            <div class="metric"><div class="k">最大回撤</div><div class="v green">{{d.res.max_drawdown==null?'—':pct(-d.res.max_drawdown)}}</div></div>
          </div>
          <div v-if="d.res.same_cash_baseline" class="sub">相同资金到达计划的普通定投收益 {{pct(d.res.same_cash_baseline.profit_pct)}}</div>
          <div v-if="d.res.lump_sum" class="sub">另列假设情景：{{d.res.lump_sum.assumption}}，收益 {{pct(d.res.lump_sum.profit_pct)}}。</div>
          <div class="sub">闲置现金 {{money(d.res.idle_cash)}} · 费用 {{money(d.res.total_fee)}} · 时间加权收益 {{pct(d.res.time_weighted_return)}}</div>
          <div ref="dcac" v-chart class="chart" style="height:240px;margin-top:8px"></div>
        </div>
      </div>
    </div>

    <!-- ============ 基金筛选 ============ -->
    <div v-if="tab==='screen'">
      <div class="card"><div class="row">
        <div><label>类型</label><select v-model="sc.type"><option v-for="t in fundTypes" :value="t">{{t}}</option></select></div>
        <div><label>排序</label><select v-model="sc.sort"><option v-for="o in sortOpts" :value="o.k">{{o.t}}</option></select></div>
        <div><label>取前 N</label><input type="number" v-model.number="sc.n" style="width:80px"/></div>
        <div><label>近1年≥%</label><input type="number" v-model.number="sc.min1y" placeholder="不限" style="width:80px"/></div>
        <div><label>费率≤%</label><input type="number" step="0.1" v-model.number="sc.maxFee" placeholder="不限" style="width:80px"/></div>
        <button :disabled="sc.loading" @click="runScreen">{{sc.loading?'筛选中…':'筛选'}}</button>
      </div><p class="sub" style="margin:6px 0 0">同类排行(乐咕乐股/东财),收益为百分比。可加近1年收益下限/费率上限。缓存 1h。</p></div>
      <div v-if="sc.err" class="err">{{sc.err}}</div>
      <div v-if="sc.rows" class="card">
        <h3>{{sc.rows.length}} 只</h3>
        <div v-if="sc.rows.length" class="table-wrap" tabindex="0" aria-label="基金筛选结果"><table><thead><tr><component :is="sortHeaderSc" v-for="c in scCols" :key="c" :column="c" :label="scZh(c)"/></tr></thead>
          <tbody><tr v-for="(r,i) in sortedSc" :key="i"><td v-for="c in scCols">{{scCell(r,c)}}</td></tr></tbody></table></div>
        <div v-else class="loading">无结果。</div>
      </div>
    </div>

    <!-- ============ 指数估值 ============ -->
    <div v-if="tab==='val'">
      <div class="card"><div class="row">
        <div><label>宽基指数</label><select v-model="vl.index" @change="runVal"><option v-for="i in valIndexes" :value="i">{{i}}</option></select></div>
        <button :disabled="vl.loading" @click="runVal">{{vl.loading?'加载中…':'查估值'}}</button>
      </div><p class="sub" style="margin:6px 0 0">滚动PE历史分位 → 估值档位 + 定投倍数(低估多投/高估暂停)。驱动估值定投择时。</p></div>
      <div v-if="vl.err" class="err">{{vl.err}}</div>
      <div v-if="vl.data&&vl.data.pe" class="card">
        <h3>{{vl.data.index}} <span class="pill" :class="valCls(vl.data.level)">{{vl.data.level}}</span></h3>
        <div class="metrics">
          <div class="metric"><div class="k">滚动PE</div><div class="v">{{fmt(vl.data.pe)}}</div></div>
          <div class="metric"><div class="k">历史分位</div><div class="v">{{fmt(vl.data.percentile)}}%</div></div>
          <div class="metric"><div class="k">定投倍数</div><div class="v" :class="vl.data.multiplier>1?'red':(vl.data.multiplier<1?'green':'')">{{vl.data.multiplier}}×</div></div>
        </div>
        <p class="sub" style="margin-top:10px">数据 {{vl.data.start}} ~ {{vl.data.end}}（{{vl.data.n}} 个交易日,{{vl.data.source}}）。分位越低越便宜;倍数=建议定投金额相对基准的倍数。</p>
      </div>
    </div>

    <!-- ============ 基金对比 ============ -->
    <div v-if="tab==='cmp'">
      <div class="card"><div class="row" style="flex-wrap:wrap">
        <div style="flex:1;min-width:240px"><label>基金代码(逗号分隔,2-6 只)</label><input v-model="cp.codes" placeholder="如 110011,005827,161725" style="width:100%"/></div>
        <div><label>对比区间</label><select v-model.number="cp.lookback"><option :value="0">最大重叠</option><option :value="365">近1年</option><option :value="1095">近3年</option><option :value="1825">近5年</option></select></div>
        <button :disabled="cp.loading" @click="runCompare">{{cp.loading?'对比中…':'对比'}}</button>
      </div>
      <p class="sub" style="margin:6px 0 0">取各基金净值的**共同时间窗**(成立晚的决定起点),各自归一到 1.0 公平比较。也可从持仓快速选:
        <a v-for="c in mineCodes.slice(0,8)" :key="c" class="link" style="cursor:pointer;margin-right:6px" @click="addCmp(c)">+{{c}}</a></p></div>
      <div v-if="cp.err" class="err">{{cp.err}}</div>
      <div v-if="cp.data&&cp.data.funds&&cp.data.funds.length" class="card">
        <h3>对比结果 <span class="sub">{{cp.data.common_start}} ~ {{cp.data.common_end}} ({{cp.data.n_days}}天)<span v-if="cp.data.skipped&&cp.data.skipped.length">·跳过 {{cp.data.skipped.join(',')}}</span></span></h3>
        <table>
          <thead><tr><th>代码</th><th>名称</th><th>总收益</th><th>年化</th><th>最大回撤</th><th>夏普</th><th>卡玛</th><th>年化波动</th></tr></thead>
          <tbody><tr v-for="(f,i) in cp.data.funds" :key="f.code">
            <td><span :style="{color:cmpColor(i),fontWeight:700}">●</span> {{f.code}}</td>
            <td>{{f.name}}</td>
            <td :class="cls(f.metrics.total_return)">{{pctv(f.metrics.total_return)}}</td>
            <td :class="cls(f.metrics.annualized_return)">{{pctv(f.metrics.annualized_return)}}</td>
            <td class="green">{{pctv(f.metrics.max_drawdown!=null?-f.metrics.max_drawdown:null)}}</td>
            <td>{{f.metrics.sharpe!=null?f.metrics.sharpe.toFixed(2):'—'}}</td>
            <td>{{f.metrics.calmar!=null?f.metrics.calmar.toFixed(2):'—'}}</td>
            <td>{{pctv(f.metrics.annualized_volatility)}}</td>
          </tr></tbody>
        </table>
        <h3 style="margin-top:16px">归一净值叠加</h3>
        <svg v-if="cmpChart.lines" :viewBox="'0 0 '+cmpChart.W+' '+cmpChart.H" style="width:100%;height:240px;background:var(--panel2);border-radius:6px">
          <polyline :points="cmpChart.base" fill="none" stroke="var(--bdr,#555)" stroke-width="1" stroke-dasharray="4 3"/>
          <polyline v-for="ln in cmpChart.lines" :key="ln.code" :points="ln.points" fill="none" :stroke="ln.color" stroke-width="1.6"/>
        </svg>
        <div style="font-size:12px;margin-top:4px">
          <span v-for="(f,i) in cp.data.funds" :key="f.code" :style="{color:cmpColor(i),marginRight:'14px'}">━ {{f.name.slice(0,10)}}</span>
          <span style="color:var(--bdr,#888)">┄ 本金(1.0)</span>
        </div>
      </div>
    </div>

    <!-- ============ 组合诊断 ============ -->
    <div v-if="tab==='diag'">
      <div class="card"><div class="row" style="align-items:center">
        <h3 style="margin:0">🩺 基金组合诊断</h3>
        <button class="ghost" :disabled="dg.loading&&!dg.overlap" @click="loadDiag">{{dg.loading&&!dg.overlap?'诊断中…':'↻ 刷新'}}</button>
        <button class="ghost" :disabled="dg.loading&&dg.overlap" @click="loadOverlap" title="逐只穿透重仓股,较慢">{{dg.loading&&dg.overlap?'穿透中…':'🔍 重仓穿透'}}</button>
        <span class="sub" style="margin-left:auto">净值与市值按各自日期展示，未更新部分保留状态</span>
      </div></div>
      <div v-if="dg.err" class="err">{{dg.err}}</div>

      <!-- 股+基 合并资产视图 -->
      <div class="card">
        <h3>全部资产配置 <select v-model="cv.basis" @change="loadCombined"><option value="market">市值口径</option><option value="cost">成本口径</option></select>
          <span v-if="cv.data?.allocation" class="sub">(股票+基金,{{cv.data.basis}},合计 {{money(cv.data.total)}})</span></h3>
        <div v-if="cv.loading" role="status">正在读取资产配置…</div>
        <div v-else-if="cv.err" class="err" role="alert">{{cv.err}}</div>
        <div v-for="(w,k) in cv.data?.allocation" :key="k" style="margin:6px 0">
          <div style="display:flex;justify-content:space-between;font-size:13px"><span>{{k}}</span><span>{{pct(w)}} · {{money((cv.data.amounts||{})[k])}}</span></div>
          <div style="height:8px;background:var(--panel2);border-radius:4px;overflow:hidden"><div :style="{width:(w*100)+'%',height:'100%',background:barColor(k)}"></div></div>
        </div>
      </div>

      <div v-if="dg.data&&dg.data.error" class="loading">{{dg.data.error}}</div>
      <template v-if="dg.data&&!dg.data.error">
        <p class="sub" v-if="dg.data.currency_subtotals">原币已估市值
          <span v-for="(v,c) in dg.data.currency_subtotals" :key="c"> {{c}} {{money(v)}} </span>
        </p>
        <div class="row stretch">
          <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">基金数</div><div style="font-size:22px;font-weight:700">{{dg.data.n_funds}}</div></div>
          <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">基金总市值</div><div style="font-size:22px;font-weight:700">{{money(dg.data.total_mv)}}</div></div>
          <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">集中度 HHI</div><div style="font-size:22px;font-weight:700" :class="dg.data.concentration.hhi>0.25?'red':''">{{fmt(dg.data.concentration.hhi)}}</div></div>
          <div class="card flex1"><div class="k" style="color:var(--muted);font-size:12px">Top1 / Top3</div><div style="font-size:22px;font-weight:700">{{pct(dg.data.concentration.top1)}} / {{pct(dg.data.concentration.top3)}}</div></div>
        </div>

        <div class="row stretch">
          <div class="card flex1">
            <h3>大类配置</h3>
            <div v-for="(w,k) in dg.data.asset_allocation" :key="k" style="margin:6px 0">
              <div style="display:flex;justify-content:space-between;font-size:13px"><span>{{k}}</span><span>{{pct(w)}}</span></div>
              <div style="height:8px;background:var(--panel2);border-radius:4px;overflow:hidden"><div :style="{width:(w*100)+'%',height:'100%',background:barColor(k)}"></div></div>
            </div>
          </div>
          <div class="card flex1">
            <h3>类型配置</h3>
            <div v-for="(w,k) in dg.data.type_allocation" :key="k" style="margin:6px 0">
              <div style="display:flex;justify-content:space-between;font-size:13px"><span>{{k}}</span><span>{{pct(w)}}</span></div>
              <div style="height:8px;background:var(--panel2);border-radius:4px;overflow:hidden"><div :style="{width:(w*100)+'%',height:'100%',background:'#6aa9ff'}"></div></div>
            </div>
          </div>
        </div>

        <div class="card" v-if="dg.data.exposure"><h3>地域、币种与管理集中度</h3>
          <div v-for="(label,key) in {region:'地域',currency:'币种',manager:'基金经理',family_id:'基金家族'}" :key="key">
            <b>{{label}}</b><span v-for="(weight,name) in dg.data.exposure[key]" :key="name" style="margin-left:12px">{{name}} {{pct(weight)}}</span>
          </div><p class="sub">未核实的分类保留为未知；同家族份额分别记账。</p>
        </div>
        <div class="card" v-if="dg.data.advice&&dg.data.advice.length">
          <h3>诊断建议</h3>
          <ul style="margin:6px 0;padding-left:20px;line-height:1.9"><li v-for="(a,i) in dg.data.advice" :key="i">{{a}}</li></ul>
        </div>

        <div class="card">
          <h3>持仓权重(前 20)</h3>
          <table v-if="dg.data.holdings&&dg.data.holdings.length">
            <thead><tr><th>代码</th><th>名称</th><th>类型</th><th>大类</th><th>权重</th></tr></thead>
            <tbody><tr v-for="h in dg.data.holdings.slice().sort((a,b)=>b.weight-a.weight).slice(0,20)" :key="h.code">
              <td><a class="link" :href="symbolHref('fund',h.code)">{{h.code}}</a></td><td>{{h.name||'—'}}</td><td>{{h.ftype||'—'}}</td><td>{{h.asset}}</td><td>{{pct(h.weight)}}</td>
            </tr></tbody>
          </table>
        </div>

        <div class="card" v-if="dg.data.stock_overlap">
          <p v-if="dg.data.disclosure" class="sub">已披露暴露 {{pct(dg.data.disclosure.disclosed_weight)}} · 未知 {{pct(dg.data.disclosure.unknown_weight)}}；季报前十大持仓不代表全量资产。</p>
          <h3>重仓股穿透重叠 <span class="sub">(被≥2只基金共同重仓,按 基金权重×持仓占比 加权)</span></h3>
          <table v-if="dg.data.stock_overlap.length">
            <thead><tr><th>股票</th><th>出现基金数</th><th>合并权重</th></tr></thead>
            <tbody><tr v-for="(o,i) in dg.data.stock_overlap" :key="i"><td>{{o.stock}}</td><td>{{o.in_funds}}</td><td>{{pct(o.combined_weight)}}</td></tr></tbody>
          </table>
          <div v-else class="loading">无显著重叠(或持仓穿透数据不足)。</div>
        </div>
      </template>
    </div>

    <!-- ============ 定投计划 ============ -->
    <div v-if="tab==='plans'">
      <p v-if="m.txnError" role="alert" class="err">{{m.txnError}} <button class="ghost" @click="loadTransactions">重试</button></p>
      <div class="card" v-if="m.txns&&m.txns.length">
        <h3>申赎流水(最近)</h3>
        <div class="table-wrap" tabindex="0" aria-label="申赎流水"><table>
          <thead><tr><th>日期</th><th>代码</th><th>名称</th><th>类型</th><th>净值</th><th>份额</th><th>金额</th><th>持有后份额</th></tr></thead>
          <tbody><tr v-for="(x,i) in m.txns" :key="i">
            <td>{{(x.trade_date||x.created_at||'').slice(0,10)}}</td><td><a class="link" :href="symbolHref('fund',x.code)">{{x.code}}</a></td><td>{{x.name||'—'}}</td>
            <td>{{x.txn_type}}</td><td>{{fmt4(x.nav)}}</td><td>{{fmt(x.shares)}}</td><td>{{money(x.amount)}}</td><td>{{fmt(x.pos_shares)}}</td>
          </tr></tbody>
        </table></div>
      </div>
      <div v-if="pl.err" class="err">{{pl.err}}</div>
      <div class="card">
        <h3>新建定投计划</h3>
        <div class="row">
          <div><label>基金代码</label><input v-model="np.code" placeholder="如 110011" style="width:120px"/></div>
          <div><label>每期金额</label><input type="number" v-model.number="np.amount" style="width:110px"/></div>
          <div><label>周期</label><select v-model="np.period"><option value="monthly">每月</option><option value="weekly">每周</option><option value="biweekly">每两周</option><option value="daily">每日</option></select></div>
          <div><label>计划起始日</label><input type="date" v-model="np.anchor_date"/></div>
          <div><label>扣款日</label><input type="number" v-model.number="np.day_of" style="width:80px"/></div>
          <div><label>策略</label><select v-model="np.strategy"><option value="normal">普通定额</option><option value="price_position">价格位置</option><option value="value_avg">价值平均</option></select></div>
          <div><label>止盈%</label><input type="number" v-model.number="np.target_profit_pct" placeholder="如 20" style="width:90px"/></div>
          <button :disabled="np.busy" @click="addPlan">{{np.busy?'保存中…':'新建'}}</button>
        </div>
        <p class="sub" style="margin:8px 0 0">后台计划任务运行时会生成到期待办，确认实际成交后更新份额；止盈目标留空表示不设。</p>
      </div>
      <div class="card">
        <h3>定投计划列表 <button class="ghost" style="float:right" @click="loadPlans">↻ 刷新</button></h3>
        <div v-if="pl.plans&&pl.plans.length" class="table-wrap" tabindex="0" aria-label="定投计划列表"><table>
          <thead><tr><th>代码</th><th>名称</th><th>金额</th><th>周期</th><th>扣款日</th><th>策略</th><th>止盈%</th><th>启用</th><th>操作</th></tr></thead>
          <tbody><tr v-for="p in pl.plans" :key="p.id">
            <td><a class="link" :href="symbolHref('fund',p.code)">{{p.code}}</a></td><td>{{p.name||'—'}}</td><td>{{money(p.amount)}}</td><td>{{periodCn(p.period)}}</td>
            <td>{{p.day_of}}<span v-if="!p.anchor_date" class="sub"> · 起始日待核验</span><div v-if="!p.anchor_date"><input type="date" v-model="p.new_anchor"/><button @click="setAnchor(p)">设置起始日</button></div></td><td>{{stratCn(p.strategy)}}</td><td>{{p.target_profit_pct?p.target_profit_pct+'%':'—'}}</td>
            <td>{{p.enabled?'✅':'⏸'}}</td>
            <td><span class="link" style="cursor:pointer" @click="togglePlan(p)">{{p.enabled?'停用':'启用'}}</span>
              &nbsp;<span class="link-del" style="cursor:pointer" @click="delPlan(p)">删除</span></td>
          </tr></tbody>
        </table></div>
        <div v-else class="loading">暂无定投计划。</div>
      </div>
    </div>
  </div>`,
  setup(props){
    const tab = ref(props.initialCode?'query':'mine')
    const fundWorkspace = ref(null)
    const tradePrefill = ref(null)
    const workspaceMode = computed(()=>({mine:'overview',plans:'plans',screen:'research',query:'experiments',diag:'portfolio'})[tab.value]||'')
    // —— 我的基金 ——
    const m = reactive({ holdings:null, txns:null, txnError:'', err:'', overview:null, navBusy:false, removing:false })
    const { sortHeader, sorted: sortedHoldings } = useSort(()=>m.holdings, 'mv', -1)
    const hasForeign = computed(()=>m.holdings?.some(h=>h.currency && h.currency!=='CNY'))
    const totalMv = computed(()=>m.overview?.total_mv)
    const totalCost = computed(()=> !m.holdings || hasForeign.value ? null : (m.holdings||[]).reduce((s,h)=>s+(h.cost||0),0))
    const totalPnl = computed(()=> hasForeign.value ? null : (m.holdings||[]).some(h=>h.pnl!=null)?(m.holdings||[]).reduce((s,h)=>s+(h.pnl??0),0):null)
    const totalPnlPct = computed(()=> {if(hasForeign.value)return null;const cost=(m.holdings||[]).filter(h=>h.pnl!=null).reduce((s,h)=>s+(h.cost||0),0);return cost&&totalPnl.value!=null?totalPnl.value/cost:null})
    const todayPnl = computed(()=>m.overview?.confirmed_daily_pnl)
    function acceptOverview(overview){
      m.overview=overview
      m.holdings=overview.holdings
    }
    const loadMine=()=>fundWorkspace.value?.reload()
    let transactionVersion=0
    async function loadTransactions(){
      const version=++transactionVersion
      m.txnError=''
      try{
        const rows=await api('/api/fund/transactions?recent=30')
        if(version===transactionVersion)m.txns=rows
      }catch(error){
        if(version===transactionVersion){
          m.txns=null
          m.txnError='流水读取失败，'+error.message
        }
      }
    }
    async function del(holding){
      if(m.removing || !confirm(`移除 ${holding.name || holding.code} 的当前持有记录？历史流水会保留。`)) return
      m.removing = true; m.err = ''
      try{ await api('/api/fund/holdings/'+holding.code,{method:'DELETE'}); await loadMine() }
      catch(e){ m.err=''+e }finally{ m.removing=false }
    }
    async function navRefresh(){
      m.navBusy=true; m.err=''
      try{ const r = await api('/api/fund/nav-refresh',{method:'POST'}); await loadMine() }
      catch(e){ m.err=''+e }finally{ m.navBusy=false }
    }
    function useForTxn(){ tradePrefill.value={code:f.loadedCode}; tab.value='plans' }

    // —— 查询 · 回测 ——
    const f = reactive({ code:props.initialCode||'110011', loadedCode:'', info:null, score:null, err:'', loading:false })
    const d = reactive({ amount:1000, period:'monthly', day:5, strategy:'normal', res:null, loading:false, cmp:null, cmpLoading:false })
    const ap = reactive({ data:null, err:'', loading:false })
    let queryRevision = 0
    const navc = ref(), dcac = ref()
    watch([navc,()=>f.nav],([el,rows])=>{
      if(el&&rows?.length)lineChart(el,rows,'date','nav','#26c281')
    },{flush:'post'})
    watch([dcac,()=>d.res?.equity_curve],([el,rows])=>{
      if(el&&rows?.length)lineChart(el,rows,'date','value','#f5a623')
    },{flush:'post'})
    // —— 基金档案(重仓股/评级/基本信息,异步懒加载,不阻塞主查询)——
    const ex = reactive({ data:null, loading:false })
    const thList = computed(()=> (ex.data&&ex.data.top_holdings&&ex.data.top_holdings.holdings)||[])
    const basicOf = k => (ex.data&&ex.data.basic&&ex.data.basic[k])||null
    const stars = v => { const n=Math.round(Number(v)||0); return n>0?'★'.repeat(n):'—' }
    const feeFmt = v => v==null?'—':((Number(v)<1?Number(v)*100:Number(v)).toFixed(2)+'%')  // 评级表费率为小数(0.0015=0.15%)
    async function loadExtras(code, revision){
      ex.loading=true; ex.data=null
      try{
        const data = await api('/api/fund/'+code+'/extras')
        if(revision === queryRevision) ex.data = data
      }catch(e){}
      finally{ if(revision === queryRevision) ex.loading=false }
    }
    function search(){
      const value=f.code.trim()
      const code=/^\d{1,6}$/.test(value)?value.padStart(6,'0'):''
      const target=symbolHref('fund',code)
      if(!target){ f.err='请填写六位基金代码'; return }
      f.code=props.initialCode||code
      if(code===props.initialCode)return load()
      location.hash=target
    }
    async function load(){
      if(f.loading) return
      const code = f.code.trim()
      if(!code){ f.err='请填写基金代码'; return }
      const revision = ++queryRevision
      Object.assign(f, {loadedCode:code, loading:true, err:'', info:null, score:null, nav:null})
      Object.assign(d, {res:null, loading:false, cmp:null, cmpLoading:false})
      Object.assign(ap, {data:null, err:'', loading:false})
      Object.assign(ex, {data:null, loading:false})
      try{
        f.info = await api('/api/fund/'+code)
        void loadExtras(code, revision)
        const parts = await Promise.allSettled([
          api('/api/fund/'+code+'/nav').then(rows=>{f.nav=rows}),
          api('/api/fund/'+code+'/score?extras=false').then(data=>{f.score=data})
        ])
        f.err=parts.flatMap((result,index)=>result.status==='rejected'
          ? [(['净值','评分'][index])+'读取失败，'+result.reason.message] : []).join('。')
      }catch(e){ f.err=''+e }finally{ f.loading=false }
    }
    async function runDca(){
      const revision = queryRevision
      d.loading=true; d.res=null
      try{
        const result = await api('/api/fund/dca-backtest',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({code:f.loadedCode, amount:d.amount, period:d.period, strategy:d.strategy, day:d.day})})
        if(revision !== queryRevision) return
        d.res = result
        if(result.error){ f.err=result.error; return }
        void fundWorkspace.value?.reload()
      }catch(e){ if(revision === queryRevision) f.err=''+e }
      finally{ if(revision === queryRevision) d.loading=false }
    }
    async function runDcaCompare(){
      const revision = queryRevision
      d.cmpLoading=true; d.cmp=null
      try{
        const r = await api('/api/fund/dca-compare',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({code:f.loadedCode, amount:d.amount, period:d.period, day:d.day})})
        if(revision === queryRevision) d.cmp = r.results
      }catch(e){ if(revision === queryRevision) f.err=''+e }
      finally{ if(revision === queryRevision) d.cmpLoading=false }
    }

    // —— 定投计划 ——
    const pl = reactive({ plans:null, err:'' })
    const np = reactive({ code:'', amount:1000, period:'monthly', day_of:1, anchor_date:'', strategy:'normal', target_profit_pct:null, busy:false })
    const periodCn = p => ({monthly:'每月',biweekly:'每两周',weekly:'每周',daily:'每日'}[p]||p)
    const stratCn = s => ({normal:'普通定额',valuation:'真实估值',price_position:'价格位置',value_avg:'价值平均'}[s]||s)
    async function loadPlans(){
      pl.err=''
      try{ pl.plans = await api('/api/fund/plans') }catch(e){ pl.err=''+e }
    }
    async function addPlan(){
      if(!np.code){ pl.err='请填基金代码'; return }
      np.busy=true; pl.err=''
      try{
        await api('/api/fund/plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
          code:np.code, amount:np.amount, period:np.period, day_of:np.day_of, anchor_date:np.anchor_date||null, strategy:np.strategy,
          target_profit_pct:np.target_profit_pct||null })})
        await Promise.all([loadPlans(),fundWorkspace.value?.reload()])
      }catch(e){ pl.err=''+e }finally{ np.busy=false }
    }
    async function setAnchor(p){
      try{ await api('/api/fund/plan/'+p.id+'/settings',{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({fields:{anchor_date:p.new_anchor}})});await Promise.all([loadPlans(),fundWorkspace.value?.reload()]) }catch(e){pl.err=String(e)}
    }
    async function togglePlan(p){
      pl.err=''
      try{ await api('/api/fund/plan/'+p.id+'/toggle',{method:'POST'}); await Promise.all([loadPlans(),fundWorkspace.value?.reload()]) }
      catch(e){ pl.err=''+e }
    }
    async function delPlan(p){
      if(!confirm('删除定投计划 '+(p.name||p.code)+'?')) return
      pl.err=''
      try{ await api('/api/fund/plan/'+p.id,{method:'DELETE'}); await Promise.all([loadPlans(),fundWorkspace.value?.reload()]) }
      catch(e){ pl.err=''+e }
    }

    // —— 组合诊断 ——
    const dg = reactive({ data:null, err:'', loading:false, overlap:false })
    const cv = reactive({ data:null, err:'', loading:false, basis:'market' })
    const BAR_COLORS = { '权益':'#e0533d', '固收':'#3da35d', '现金':'#888', '配置':'#b07ad0', '其他':'#c0a020', '未知':'#666', '股票':'#e0533d' }
    const barColor = k => { for(const key in BAR_COLORS){ if((k||'').includes(key)) return BAR_COLORS[key] } return '#6aa9ff' }
    const readDiagnosis = latestRead(dg)
    const readCombined = latestRead(cv)
    const loadCombined = ()=>readCombined('/api/fund/combined-view?basis='+cv.basis)
    function loadDiag(){
      dg.overlap=false
      return Promise.all([readDiagnosis('/api/fund/diagnose'), loadCombined()])
    }
    function loadOverlap(){
      dg.overlap=true
      return readDiagnosis('/api/fund/diagnose?overlap=true')
    }

    // —— 基金对比 ——
    const CMP_COLORS = ['#e0533d','#3da35d','#e0a030','#6aa9ff','#b07ad0','#40c0c0']
    const cmpColor = i => CMP_COLORS[i % CMP_COLORS.length]
    const cp = reactive({ codes:'', lookback:0, data:null, err:'', loading:false })
    const mineCodes = computed(()=> (m.holdings||[]).map(h=>h.code))
    const pctv = pct
    function addCmp(c){ const set=cp.codes.split(/[,，\s]+/).map(x=>x.trim()).filter(Boolean); if(!set.includes(c)) set.push(c); cp.codes=set.join(',') }
    const readCompare=latestRead(cp,{data:null},data=>data?.error?{err:data.error}:{data})
    watch(()=>[cp.codes,cp.lookback],()=>readCompare(),{flush:'sync'})
    function runCompare(){
      const cs=cp.codes.split(/[,，\s]+/).map(x=>x.trim()).filter(Boolean)
      if(cs.length<2){ cp.err='请至少填 2 只基金代码'; return }
      return readCompare('/api/fund/compare?codes='+encodeURIComponent(cs.join(','))+'&lookback_days='+cp.lookback)
    }
    const cmpChart = computed(()=>{
      const fs = cp.data&&cp.data.funds; if(!fs||!fs.length) return {lines:null}
      const W=640,H=220,pad=8
      let tmin=Infinity,tmax=-Infinity,lo=Infinity,hi=-Infinity
      fs.forEach(f=>(f.curve||[]).forEach(p=>{const t=Date.parse(p.date);if(t<tmin)tmin=t;if(t>tmax)tmax=t;if(p.nav<lo)lo=p.nav;if(p.nav>hi)hi=p.nav}))
      if(!isFinite(tmin)) return {lines:null}
      if(lo>1)lo=1; if(hi<1)hi=1; if(hi===lo)hi=lo+1; if(tmax===tmin)tmax=tmin+1
      const X=t=>pad+(t-tmin)/(tmax-tmin)*(W-2*pad)
      const Y=v=>H-pad-(v-lo)/(hi-lo)*(H-2*pad)
      const lines=fs.map((f,i)=>({code:f.code,color:cmpColor(i),points:(f.curve||[]).map(p=>X(Date.parse(p.date))+','+Y(p.nav)).join(' ')}))
      const baseY=Y(1.0)
      return {W,H,lines,base:pad+','+baseY+' '+(W-pad)+','+baseY}
    })

    // —— AI 研判面板 ——
    async function loadPanel(){
      const revision = queryRevision
      ap.loading=true; ap.err=''; ap.data=null
      try{
        const data = await api('/api/fund/'+f.loadedCode+'/ai-panel',{method:'POST'})
        if(revision === queryRevision) ap.data = data
      }catch(e){ if(revision === queryRevision) ap.err=''+e }
      finally{ if(revision === queryRevision) ap.loading=false }
    }
    // —— 基金筛选 ——
    const FUND_TYPES = ['股票型','混合型','债券型','指数型','QDII','LOF','FOF','全部']
    const SORT_OPTS = [{k:'r_1y',t:'近1年'},{k:'r_3m',t:'近3月'},{k:'r_6m',t:'近6月'},{k:'r_3y',t:'近3年'},{k:'r_ytd',t:'今年'},{k:'r_1m',t:'近1月'}]
    const SC_COLS = ['code','name','r_1m','r_3m','r_6m','r_1y','r_3y','fee']
    const SC_ZH = {code:'代码',name:'名称',r_1m:'近1月',r_3m:'近3月',r_6m:'近6月',r_1y:'近1年',r_3y:'近3年',fee:'费率'}
    const sc = reactive({ type:'股票型', sort:'r_1y', n:20, min1y:null, maxFee:null, rows:null, err:'', loading:false })
    const { sortHeader:sortHeaderSc, sorted:sortedSc } = useSort(()=> sc.rows, '', 1)
    const readScreen=latestRead(sc,{rows:null},rows=>({rows}))
    watch(()=>[sc.type,sc.sort,sc.n,sc.min1y,sc.maxFee],()=>readScreen(),{flush:'sync'})
    function runScreen(){
      let u = '/api/fund/screen?type='+encodeURIComponent(sc.type)+'&sort_by='+sc.sort+'&top_n='+sc.n
      if(sc.min1y!=null && sc.min1y!=='') u += '&min_1y='+sc.min1y
      if(sc.maxFee!=null && sc.maxFee!=='') u += '&max_fee='+sc.maxFee
      return readScreen(u)
    }
    const scZh = c => SC_ZH[c]||c
    const scCell = (r,c) => { const v=r[c]; if(v==null) return '—'; if(c.startsWith('r_')||c==='fee') return (+v).toFixed(2)+'%'; return v }
    // —— 指数估值 ——
    const VAL_INDEXES = ['上证50','沪深300','中证500','中证1000','创业板50']
    const vl = reactive({ index:'沪深300', data:null, err:'', loading:false })
    const readVal=latestRead(vl,{data:null},data=>data?.error?{err:data.error}:{data})
    const runVal=()=>readVal('/api/fund/valuation?index='+encodeURIComponent(vl.index))
    const valCls = lv => /低估/.test(lv||'')?'red':(/高估/.test(lv||'')?'green':'')

    watch(tab,mode=>{
      if(mode==='plans'){
        void loadTransactions()
        if(!pl.plans)void loadPlans()
      }
    })
    onMounted(()=>{ if(props.initialCode)void load() })
    return { tab, symbolHref, m, fundWorkspace, hcols:HCOLS, sortedHoldings, sortHeader, totalMv, totalCost, totalPnl, totalPnlPct, todayPnl,
             loadMine, acceptOverview, loadTransactions, navRefresh, tradePrefill, workspaceMode, del, useForTxn,
             f, d, navc, dcac, load, search, runDca, runDcaCompare, pl, np, periodCn, stratCn, loadPlans, addPlan, setAnchor, togglePlan, delPlan,
             ap, loadPanel,
             ex, thList, basicOf, stars, feeFmt,
             dg, cv, loadDiag, loadOverlap, loadCombined, barColor,
             cp, runCompare, cmpColor, cmpChart, pctv, mineCodes, addCmp,
             sc, fundTypes:FUND_TYPES, sortOpts:SORT_OPTS, scCols:SC_COLS, scZh, scCell, sortHeaderSc, sortedSc, runScreen,
             vl, valIndexes:VAL_INDEXES, runVal, valCls,
             fmt, fmt4, pct, money, cls }
  }
}
