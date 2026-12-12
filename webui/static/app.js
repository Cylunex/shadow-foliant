import { createApp, shallowRef, ref, computed, h, onMounted, onUnmounted, nextTick, KeepAlive } from 'vue'
import { api, disposeChart } from './lib.js'
import IndexBar from './indexbar.js'

const ICONS = {
  overview:'<path d="M4 13h6V4H4v9Zm0 7h6v-5H4v5Zm10 0h6v-9h-6v9Zm0-16v5h6V4h-6Z"/>',
  sun:'<circle cx="12" cy="12" r="3.5"/><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/>',
  portfolio:'<path d="M4 19V9m5 10V5m6 14v-7m5 7V3"/>',
  trade:'<path d="M5 7h14M7 3 3 7l4 4m10 2 4 4-4 4M3 17h14"/>',
  broom:'<path d="m15 4 5 5-8 8-5-5 8-8Z"/><path d="m7 12-3 3c-2 2-1 5-1 5s3 1 5-1l3-3"/>',
  fund:'<path d="M3 10h18M5 10v8m4-8v8m6-8v8m4-8v8M3 21h18M12 3l9 5H3l9-5Z"/>',
  stock:'<path d="M4 18 9 12l4 3 7-10"/><path d="M15 5h5v5"/>',
  target:'<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  diamond:'<path d="m12 3 8 6-8 12L4 9l8-6Z"/><path d="M4 9h16M9 3l-2 6 5 12 5-12-2-6"/>',
  brain:'<path d="M9.5 4.5A3.5 3.5 0 0 0 6 8v1a3 3 0 0 0-1 5.8V16a3 3 0 0 0 4.5 2.6M14.5 4.5A3.5 3.5 0 0 1 18 8v1a3 3 0 0 1 1 5.8V16a3 3 0 0 1-4.5 2.6M12 4v16M8 10h4m4 4h-4"/>',
  market:'<path d="M4 18V6m5 12V9m5 9V4m5 14v-6"/>',
  eye:'<path d="M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6S2 12 2 12Z"/><circle cx="12" cy="12" r="2.5"/>',
  globe:'<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
  signal:'<path d="M4 17v3m5-8v8m5-13v13m5-17v17"/>',
  test:'<path d="M9 3h6m-5 0v5l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3"/><path d="M7 15h10"/>',
  genome:'<circle cx="8" cy="6" r="2"/><circle cx="16" cy="18" r="2"/><path d="M9.5 7.5 14.5 16.5M16 3c-5 2-8 6-8 11m0 7c5-2 8-6 8-11"/>',
  workflow:'<rect x="3" y="3" width="6" height="6" rx="1"/><rect x="15" y="15" width="6" height="6" rx="1"/><path d="M9 6h4a4 4 0 0 1 4 4v5M15 18h-4a4 4 0 0 1-4-4V9"/>',
  history:'<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5m4-2v6l4 2"/>',
  settings:'<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.6v.2h-4V21a1.7 1.7 0 0 0-1-1.6 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9A1.7 1.7 0 0 0 3 14H3v-4h.1a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.9L4.2 7 7 4.2l.1.1a1.7 1.7 0 0 0 1.9.3A1.7 1.7 0 0 0 10 3V3h4v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.7 1.7 0 0 0 1.6 1h.2v4H21a1.7 1.7 0 0 0-1.6 1Z"/>',
}

const NAV_GROUPS = [
  { title:'工作台', items:[
    { k:'cockpit', icon:'overview', t:'项目总览', desc:'Agent 与运行状态', load:()=>import('./pages/cockpit.js'), admin:true },
    { k:'briefing', icon:'sun', t:'晨间策略', desc:'盘前重点与持仓', load:()=>import('./pages/briefing.js'), admin:true },
  ]},
  { title:'资产管理', items:[
    { k:'port', icon:'portfolio', t:'持仓总览', desc:'盈亏、风险与绩效', load:()=>import('./pages/portfolio.js'), admin:true },
    { k:'trade', icon:'trade', t:'成交记录', desc:'交易与归因', load:()=>import('./pages/trade.js'), admin:true },
    { k:'exit', icon:'broom', t:'清仓助手', desc:'退出优先级', load:()=>import('./pages/exit.js'), admin:true },
    { k:'fund', icon:'fund', t:'基金定投', desc:'净值与计划', load:()=>import('./pages/fund.js'), admin:true },
  ]},
  { title:'投研中心', items:[
    { k:'stock', icon:'stock', t:'股票研究', desc:'行情与深度分析', load:()=>import('./pages/stock.js') },
    { k:'screen', icon:'target', t:'综合选股', desc:'TOP15 与最终 TOP5', load:()=>import('./pages/screen.js') },
    { k:'market', icon:'market', t:'市场全景', desc:'指数、资金与新闻', load:()=>import('./pages/market.js') },
    { k:'sector', icon:'stock', t:'板块轮动', desc:'行业与题材', load:()=>import('./pages/sector.js') },
    { k:'macro', icon:'globe', t:'宏观周期', desc:'周期与外部变量', load:()=>import('./pages/macro.js') },
    { k:'convertible', icon:'diamond', t:'可转债', desc:'双低筛选', load:()=>import('./pages/convertible.js') },
    { k:'mx', icon:'brain', t:'妙想 AI', desc:'外部第二意见', load:()=>import('./pages/miaoxiang.js') },
  ]},
  { title:'策略与自动化', items:[
    { k:'monitor', icon:'eye', t:'监测盯盘', desc:'条件与提醒', load:()=>import('./pages/monitor.js'), admin:true },
    { k:'reco', icon:'stock', t:'推荐跟踪', desc:'真实盈亏闭环', load:()=>import('./pages/reco.js'), admin:true },
    { k:'signals', icon:'signal', t:'决策信号', desc:'动作与后验', load:()=>import('./pages/signals.js'), admin:true },
    { k:'backtest', icon:'test', t:'策略回测', desc:'组合与归因', load:()=>import('./pages/backtest.js') },
    { k:'genome', icon:'genome', t:'策略进化', desc:'上线集与 A/B', load:()=>import('./pages/genome.js') },
    { k:'workflow', icon:'workflow', t:'AI 工作流', desc:'多智能体编排', load:()=>import('./pages/workflow.js'), admin:true },
    { k:'history', icon:'history', t:'分析历史', desc:'结果与评估', load:()=>import('./pages/history.js') },
    { k:'settings', icon:'settings', t:'系统设置', desc:'任务与配置', load:()=>import('./pages/settings.js'), admin:true },
  ]},
]
const NAV = NAV_GROUPS.flatMap(group => group.items)
const PUBLIC_HOME = NAV.find(item=>!item.admin)

function iconNode(name){
  return h('span', { class:'nav-icon', innerHTML:`<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]||ICONS.overview}</svg>` })
}

createApp({
  setup(){
    function readRoute(){
      const [name,query]=(location.hash||'#cockpit').slice(1).split('?')
      const code=new URLSearchParams(query).get('code')
      const item=NAV.find(n=>n.k===name)
      return {item:item||PUBLIC_HOME,code:item&&/^[0-9]{6}$/.test(code||'')?code:''}
    }
    const initial=readRoute()
    const cur=shallowRef(initial.item), code=ref(initial.code)
    const page=shallowRef(null)
    const pageError=ref('')
    let routeVersion=0
    const scrollPositions=new Map()
    const cachePages=new Set(['stock','screen','port','trade','reco','exit','fund','briefing','history'])
    const pageKey=computed(()=>cur.value.k+(code.value?'/'+code.value:''))
    if('scrollRestoration' in history)history.scrollRestoration='manual'
    const navOpen = ref(false)
    const collapsed = ref(false)
    const theme = ref(document.documentElement.dataset.theme === 'light' ? 'light' : 'dark')
    const health = ref(null)
    const identity = ref(null)
    const identityStatus = ref('loading')
    const visibleGroups = computed(()=>NAV_GROUPS.map(group=>({
      ...group, items:group.items.filter(item=>!item.admin || identity.value?.is_admin)
    })).filter(group=>group.items.length))
    let healthTimer = null
    try { collapsed.value = localStorage.getItem('sf-nav-collapsed') === 'true' } catch(e) {}

    function toggleTheme(){
      theme.value = theme.value === 'dark' ? 'light' : 'dark'
      if (theme.value === 'light') document.documentElement.dataset.theme = 'light'
      else document.documentElement.removeAttribute('data-theme')
      try { localStorage.setItem('sf-theme', theme.value) } catch(e) {}
    }
    function toggleCollapsed(){
      collapsed.value = !collapsed.value
      try { localStorage.setItem('sf-nav-collapsed', String(collapsed.value)) } catch(e) {}
    }
    function go(it){ location.hash = it.k; navOpen.value = false }
    function goHash(hash){ const item=visibleGroups.value.flatMap(g=>g.items).find(n=>n.k===hash); if(item) go(item) }
    async function loadHealth(){ try { health.value = await api('/api/health') } catch(e) { health.value = null } }
    async function loadIdentity(){
      identityStatus.value='loading'
      try {
        identity.value = await api('/api/auth/me')
        identityStatus.value='ready'
        await onHash(false)
      } catch(e) { identityStatus.value='error' }
    }
    async function onHash(event){
      if(identityStatus.value!=='ready')return
      const version=++routeVersion
      const next=readRoute()
      if(next.item.admin&&!identity.value?.is_admin){
        next.item=cur.value.admin?PUBLIC_HOME:cur.value
        next.code=cur.value.admin?'':code.value
      }
      const hash='#'+next.item.k+(next.code?'?code='+next.code:'')
      if(location.hash!==hash)history.replaceState(history.state,'',hash)
      if(event!==false)scrollPositions.set(pageKey.value,window.scrollY)
      const changed=cur.value!==next.item || code.value!==next.code
      cur.value=next.item
      code.value=next.code
      pageError.value=''
      if(changed)page.value=null
      try {
        const module=await next.item.load()
        if(version!==routeVersion)return
        page.value=module.default
      } catch {
        if(version===routeVersion)pageError.value='页面加载失败，请检查网络后重试。'
        return
      }
      await nextTick()
      if(version!==routeVersion)return
      window.scrollTo(0,scrollPositions.get(pageKey.value)||0)
      window.dispatchEvent(new Event('resize'))
    }
    function renderPage(){
      const name=cur.value.k
      const props={key:pageKey.value}
      if(['stock','fund','trade','monitor'].includes(name))props.initialCode=code.value
      if(name==='stock'||name==='screen')props.canUseHoldings=Boolean(identity.value?.is_admin)
      return h(page.value,props)
    }
    onMounted(()=>{
      window.addEventListener('hashchange', onHash)
      loadIdentity(); loadHealth(); healthTimer=setInterval(()=>{ if(!document.hidden) loadHealth() }, 60000)
    })
    onUnmounted(()=>{ window.removeEventListener('hashchange', onHash); if(healthTimer) clearInterval(healthTimer) })

    return () => [
      h('div', { class:'appbar' }, [
        h('button', { class:'icon-button hamburger', 'aria-label':'打开菜单', onClick:()=>{ navOpen.value=!navOpen.value } }, '☰'),
        h('div', { class:'mobile-brand' }, [h('span',{class:'brand-mark'},'S'), h('span',identityStatus.value==='ready'?cur.value.t:'投资工作台')]),
        h('span',{class:['status-dot',health.value?.status==='ok'?'ready':'offline']}),
        h('button', { class:'icon-button', 'aria-label':'切换主题', onClick:toggleTheme }, theme.value==='dark'?'☾':'☀'),
      ]),
      h('div', { class:['nav-backdrop',{show:navOpen.value}], onClick:()=>{navOpen.value=false} }),
      h('aside', { class:['sidebar',{open:navOpen.value,collapsed:collapsed.value}] }, [
        h('div',{class:'brand-row'},[
          h('div',{class:'brand',onClick:()=>goHash('cockpit')},[
            h('span',{class:'brand-mark'},'S'),
            h('span',{class:'brand-copy'},[h('b','shadow-foliant'),h('small','A 股智能投研')]),
          ]),
          h('button',{class:'collapse-btn','aria-label':collapsed.value?'展开侧栏':'收起侧栏',onClick:toggleCollapsed},collapsed.value?'›':'‹'),
        ]),
        h('nav',{class:'nav-scroll'},visibleGroups.value.map(group=>h('section',{class:'nav-section'},[
          h('div',{class:'nav-section-title'},group.title),
          ...group.items.map(it=>h('button',{
            class:['nav-item',{active:cur.value.k===it.k}],'aria-current':cur.value.k===it.k?'page':undefined,'aria-label':it.t,title:collapsed.value?it.t:'',onClick:()=>go(it)
          },[iconNode(it.icon),h('span',{class:'nav-copy'},[h('b',it.t),h('small',it.desc)])]))
        ]))),
        h('details',{class:'sidebar-footer',
          onFocusout:event=>{
            if(!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open=false
          },
          onKeydown:event=>{
            if(event.key!=='Escape'||!event.currentTarget.open)return
            event.preventDefault()
            event.currentTarget.open=false
            event.currentTarget.querySelector('summary').focus()
          },
        },[
          h('summary',{class:'runtime-state','aria-label':'账户和服务状态',title:'账户和服务状态'},[
            h('span',{class:['status-dot',health.value?.status==='ok'?'ready':'offline']}),
            h('span',{class:'runtime-copy'},[
              h('b',health.value?.status==='ok'?'服务正常':'连接不可用'),
              h('small',identity.value?.display_name || identity.value?.username || '已登录'),
            ]),
            h('span',{'aria-hidden':'true'},'⋯'),
          ]),
          h('div',{class:'sidebar-footer-panel'},[
            h('p',[h('b',identity.value?.display_name || identity.value?.username || '已登录'),
              h('small',health.value?.status==='ok'?'服务正常':'连接不可用')]),
            identity.value?.is_admin ? h('a',{class:'sidebar-footer-action',href:'notifications'},'通知记录') : null,
            h('button',{class:'sidebar-footer-action',type:'button',onClick:toggleTheme},theme.value==='dark'?'使用浅色主题':'使用深色主题'),
            h('form',{method:'post',action:'/auth/logout'},[
              h('button',{class:'sidebar-footer-action',type:'submit'},'退出本站')
            ]),
            h('form',{method:'post',action:'/auth/logout/all'},[
              h('button',{class:'sidebar-footer-action',type:'submit'},'退出全部 Shadow 应用')
            ]),
          ])
        ])
      ]),
      h('main',{class:['main',{expanded:collapsed.value}]},[
        h('header',{class:'page-topbar'},[
          h('div',[h('div',{class:'page-kicker'},visibleGroups.value.find(g=>identityStatus.value==='ready'&&g.items.includes(cur.value))?.title||'工作台'),h('div',{class:'page-title'},identityStatus.value==='ready'?cur.value.t:'投资工作台')]),
          h('div',{class:'page-tools'},[
            h('span',{class:'market-legend'},[h('i',{class:'up'}), '红涨', h('i',{class:'down'}), '绿跌']),
            h('button',{class:'icon-button desktop-theme','aria-label':'切换主题',onClick:toggleTheme},theme.value==='dark'?'☾':'☀'),
          ])
        ]),
        identityStatus.value==='ready'?h(IndexBar):null,
        h('div',{class:'page-content'},[
          identityStatus.value==='error'?h('div',{class:'card',role:'alert'},[
            h('p','暂时无法读取账户状态。'),
            h('button',{type:'button',onClick:loadIdentity},'重试'),
          ]):identityStatus.value==='loading'?h('p',{role:'status'},'正在读取账户状态…'):null,
          identityStatus.value==='ready'&&!page.value
            ? pageError.value ? h('div',{class:'card',role:'alert'},[
                h('p',pageError.value),h('button',{onClick:()=>onHash(false)},'重试')])
              : h('p',{role:'status'},'正在加载'+cur.value.t+'…') : null,
          h(KeepAlive,{max:12},()=>identityStatus.value==='ready'&&page.value&&cachePages.has(cur.value.k)?renderPage():null),
          identityStatus.value==='ready'&&page.value&&!cachePages.has(cur.value.k)?renderPage():null,
        ])
      ]),
    ]
  }
}).directive('chart',{unmounted:disposeChart}).mount('#app')
