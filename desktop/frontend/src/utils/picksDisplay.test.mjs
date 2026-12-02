import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { compileScript, compileTemplate, parse } from '@vue/compiler-sfc'
import * as vue from 'vue'
import * as refresh from './picksRefresh.mjs'
import * as recordRead from './recordRead.mjs'
import * as learningStatus from './learningStatus.mjs'
import * as recommendationQuality from './recommendationQuality.mjs'
import * as pickExplain from './pickExplain.mjs'
import * as pickLedger from './pickLedger.mjs'
import * as premarket from './premarket.mjs'
import * as opportunityDisplay from './opportunityDisplay.mjs'
import * as themeDisplay from './themeDisplay.mjs'
import * as customStockScreen from './customStockScreen.mjs'
import * as picksStrategyCatalog from './picksStrategyCatalog.mjs'

const flush = async () => { for (let n = 0; n < 30; n++) await Promise.resolve(); await vue.nextTick() }

test('only scheduled early scans identify the first scheduled full window', () => {
  const channel = { diagnostics: { windowReady: false, earliestEligibleAt: '09:42' } }
  const note = (official, scanSlot) => pickLedger.channelWindowNote(channel, { official, scanSlot }, String)
  for (const slot of ['0920', '0925', '0940']) assert.match(note(true, slot), /09:42.*按计划首个完整窗口为 09:55/)
  assert.doesNotMatch(note(false, '0940'), /09:55/)
  assert.doesNotMatch(note(true, '1455'), /09:55/)
})
const deferred = () => {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
const snapshot = (generatedAt, source = 'scheduled') => ({
  generatedAt, displaySnapshotVersion: 1, displaySource: source,
  adaptive: { generatedAt, candidates: [], status: 'completed_observations' },
})
const oldSnapshot = () => snapshot('2026-07-13T10:30:00+08:00', 'manual')
const latestSnapshot = () => snapshot('2026-10-13T10:30:00+08:00')

const builtins = [
  ['flow_heat', '资金与热点', '1'],
  ['trend_space', '趋势空间', '1'], ['theme_lead', '题材先手', '2'],
  ['divergence_strength', '分歧转强', '2'], ['countertrend_leader', '逆势领涨', '2'],
].map(([id, name, version]) => ({ id, name, version, builtin: true, enabled: true }))
const custom = { id: 'custom.pinned', name: '自定义观察', version: '1', builtin: false, enabled: true }
function strategyCatalog(extra = []) {
  const items = [...builtins, ...extra].map(item => ({ ...item }))
  return { items, availableFields: {}, defaultStrategyId: 'all', defaultStrategyFingerprint: 'all-v1',
    strategyFingerprints: Object.fromEntries(items.map(item => [item.id, item.id + '-' + item.version])) }
}
const strategySelect = '下次刷新策略'
const pinAction = '置顶此打法', unpinAction = '取消置顶'

test('the first render offers the local strategies while the engine starts and a ready engine restores the catalog', async () => {
  let ready = false, calls = 0
  const mounted = mountPicks({ GetEngineStatus: async () => ({ready}),
    GetKingPicksStrategies: async () => {
      calls++
      if (!ready) throw new Error('Daily 正在启动')
      return strategyCatalog([custom])
    },
  })
  try {
    assert.deepEqual(new Set(mounted.options(strategySelect)), new Set(['all', ...builtins.map(s => s.id)]))
    await flush()
    const before = calls
    ready = true
    await mounted.runTimer(2000)
    assert.ok(calls > before)
    assert.ok(mounted.options(strategySelect).includes(custom.id))
    assert.equal(mounted.state().selectedStrategy, 'all')
  } finally { mounted.dispose() }
})

test('a pinned strategy survives restart, a temporary choice survives rejection and is consumed by one accepted scan', async () => {
  const stored = new Map(), starts = []
  let reject = false, first = true
  const api = { GetKingPicksStrategies: async () => strategyCatalog(),
    StartKingPicksStrategyRefresh: async (_, id) => {
      starts.push(id)
      if (reject) throw new Error('扫描繁忙')
      const stamp = first ? '2026-11-23T10:01:00+08:00' : '2026-11-23T10:05:00+08:00'
      first = false
      return { task_id: 'scan-' + starts.length, status: 'completed', strategyId: id,
        strategyVersion: builtins.find(item => item.id === id).version, result: snapshot(stamp, 'manual') }
    } }
  let mounted = mountPicks(api, null, null, stored)
  try {
    await flush()
    mounted.state().selectedStrategy = 'theme_lead'; await flush()
    await mounted.click(pinAction)
    mounted.state().selectedStrategy = 'countertrend_leader'; await flush()
    await mounted.click(pinAction)
    mounted.dispose(); mounted = mountPicks(api, null, null, stored)
    await flush()
    assert.equal(mounted.state().selectedStrategy, 'countertrend_leader')
    assert.deepEqual(mounted.options(strategySelect).slice(0, 2), ['countertrend_leader', 'all'])
    assert.deepEqual(starts, [])
    mounted.state().selectedStrategy = 'divergence_strength'; await flush()
    reject = true; await mounted.state().refresh(); await flush()
    assert.equal(mounted.state().selectedStrategy, 'divergence_strength')
    reject = false; await mounted.state().refresh(); await flush()
    assert.equal(mounted.state().selectedStrategy, 'countertrend_leader')
    await mounted.state().refresh(); await flush()
    assert.deepEqual(starts, ['divergence_strength', 'divergence_strength', 'countertrend_leader'])
    await mounted.click(unpinAction)
    mounted.dispose(); mounted = mountPicks(api, null, null, stored)
    await flush()
    assert.equal(mounted.state().selectedStrategy, 'all')
    assert.equal(starts.length, 3)
  } finally { mounted.dispose() }
})

test('the last verified catalog and pinned custom choice survive restart, and a disabled rule cannot launch an all-strategy scan', async () => {
  const stored = new Map(), lateCatalog = deferred(), starts = []
  const api = { GetKingPicksStrategies: async () => strategyCatalog([custom]),
    StartKingPicksStrategyRefresh: async (_, id) => { starts.push(id); throw new Error('unexpected launch') } }
  let mounted = mountPicks(api, null, null, stored)
  try {
    await flush()
    mounted.state().selectedStrategy = custom.id; await flush()
    await mounted.click(pinAction)
    mounted.dispose()
    mounted = mountPicks({ ...api, GetKingPicksStrategies: () => lateCatalog.promise }, null, null, stored)
    assert.ok(mounted.options(strategySelect).includes(custom.id))
    assert.equal(mounted.state().selectedStrategy, custom.id)
    lateCatalog.resolve(strategyCatalog([{ ...custom, enabled: false }]))
    await flush()
    assert.equal(mounted.state().selectedStrategy, custom.id)
    assert.match(mounted.visibleText(), /不可用|停用/)
    await mounted.state().refresh(); await flush()
    assert.deepEqual(starts, [])
  } finally { lateCatalog.resolve(null); mounted.dispose() }
})

test('catalog reads that predate a strategy mutation cannot restore an outdated enabled rule', async () => {
  const old = deferred()
  let reads = 0
  const mounted = mountPicks({ GetKingPicksStrategies: () => {
    reads++
    return reads === 1 ? old.promise : Promise.resolve(strategyCatalog([{ ...custom, enabled: false }]))
  } })
  try {
    await flush()
    assert.equal(reads, 1)
    const updated = mounted.state().loadStrategies({ invalidate: true })
    await updated; await flush()
    old.resolve(strategyCatalog([custom])); await flush()
    assert.equal(mounted.options(strategySelect).includes(custom.id), false)
    assert.ok(!mounted.state().strategyCatalogError)
  } finally { old.resolve(null); mounted.dispose() }
})

test('an unpinned custom rule disabled during the preflight read aborts that click and restores the pin', async () => {
  const preflight = deferred(), starts = []
  let block = false
  const mounted = mountPicks({ GetKingPicksStrategies: () => block ? preflight.promise : Promise.resolve(strategyCatalog([custom])),
    StartKingPicksStrategyRefresh: async (_, id) => { starts.push(id); throw new Error('unexpected launch') } })
  try {
    await flush()
    mounted.state().selectedStrategy = 'trend_space'; await flush(); await mounted.click(pinAction)
    mounted.state().selectedStrategy = custom.id; await flush()
    block = true
    const sending = mounted.state().refresh()
    preflight.resolve(strategyCatalog([{ ...custom, version: '2', enabled: false }]))
    await sending; await flush()
    assert.deepEqual(starts, [])
    assert.equal(mounted.state().selectedStrategy, 'trend_space')
    assert.ok(mounted.state().refreshError)
  } finally { preflight.resolve(null); mounted.dispose() }
})

test('an incomplete catalog during a manual refresh keeps the last verified choice and sends no scan', async () => {
  const starts = []
  let valid = true
  const mounted = mountPicks({ GetKingPicksStrategies: async () => valid ? strategyCatalog([custom]) : {items: []},
    StartKingPicksStrategyRefresh: async (_, id) => { starts.push(id); throw new Error('unexpected launch') } })
  try {
    await flush()
    mounted.state().selectedStrategy = custom.id; await flush()
    valid = false
    await mounted.state().refresh(); await flush()
    assert.deepEqual(starts, [])
    assert.equal(mounted.state().selectedStrategy, custom.id)
    assert.ok(mounted.options(strategySelect).includes(custom.id))
    assert.ok(mounted.state().refreshError)
  } finally { mounted.dispose() }
})

test('a click uses the strategy selected at that moment and a later manual choice survives the receipt', async () => {
  const preflight = deferred(), starts = [], receipt = deferred()
  let block = false
  const mounted = mountPicks({ GetKingPicksStrategies: () => block ? preflight.promise : Promise.resolve(strategyCatalog()),
    StartKingPicksStrategyRefresh: (_, id) => { starts.push(id); return receipt.promise } })
  try {
    await flush()
    mounted.state().selectedStrategy = 'trend_space'; await flush(); await mounted.click(pinAction)
    mounted.state().selectedStrategy = 'theme_lead'; await flush()
    block = true
    const first = mounted.state().refresh()
    const duplicate = mounted.state().refresh()
    await flush()
    mounted.state().selectedStrategy = 'countertrend_leader'; await flush()
    preflight.resolve(strategyCatalog())
    await flush()
    assert.deepEqual(starts, ['theme_lead'])
    receipt.resolve({ task_id: 'chosen', status: 'completed', strategyId: 'theme_lead',
      strategyVersion: '2', result: latestSnapshot() })
    await Promise.all([first, duplicate]); await flush()
    assert.equal(mounted.state().selectedStrategy, 'countertrend_leader')
    assert.deepEqual(starts, ['theme_lead'])
  } finally { preflight.resolve(null); receipt.resolve(null); mounted.dispose() }
})

test('persistent pin write failure leaves the previous pin selected on restart', async () => {
  const stored = new Map(), api = { GetKingPicksStrategies: async () => strategyCatalog() }
  let mounted = mountPicks(api, null, null, stored)
  try {
    await flush()
    mounted.state().selectedStrategy = 'trend_space'; await flush()
    await mounted.click(pinAction)
    const set = stored.set.bind(stored)
    stored.set = (...args) => {
      if (args[0] === picksStrategyCatalog.PINNED_STRATEGY_KEY) throw new Error('QuotaExceededError')
      return set(...args)
    }
    mounted.state().selectedStrategy = 'theme_lead'; await flush()
    await mounted.click(pinAction)
    assert.ok(mounted.visibleText().includes(pinAction))
    mounted.dispose()
    mounted = mountPicks(api, null, null, stored); await flush()
    assert.equal(mounted.state().selectedStrategy, 'trend_space')
  } finally { mounted.dispose() }
})

test('recovering an older unfinished task retains the pinned next strategy without launching another task', async () => {
  const stored = new Map(), pending = deferred(), polled = [], starts = []
  const api = { GetKingPicksStrategies: async () => strategyCatalog(),
    StartKingPicksStrategyRefresh: async (_, id) => { starts.push(id); throw new Error('unexpected launch') } }
  let mounted = mountPicks(api, null, null, stored)
  try {
    await flush()
    mounted.state().selectedStrategy = 'trend_space'; await flush()
    await mounted.click(pinAction)
    mounted.dispose()
    const timestamp = Date.now()
    stored.set(refresh.REFRESH_TASK_KEY, JSON.stringify({ task_id:'pending-other', strategyId:'theme_lead',
      strategyVersion:'2', startedAt:timestamp }))
    mounted = mountPicks({ ...api, GetKingPicksRefreshTask: id => { polled.push(id); return pending.promise } },
      null, timestamp, stored)
    await flush()
    assert.deepEqual(polled, ['pending-other'])
    assert.equal(mounted.state().selectedStrategy, 'trend_space')
    pending.resolve({status:'completed',strategyId:'theme_lead',strategyVersion:'2',result:latestSnapshot()})
    await flush()
    assert.equal(mounted.state().selectedStrategy, 'trend_space')
    assert.deepEqual(starts, [])
  } finally { pending.resolve(null); mounted.dispose() }
})

test('the legacy scan bridge never substitutes all strategies for a specific choice', async () => {
  let calls = 0
  const mounted = mountPicks({ GetKingPicksStrategies: async () => strategyCatalog(),
    StartKingPicksRefresh: async () => {
      calls++; return {task_id: 'legacy', status:'completed', result:snapshot('2026-11-23T10:10:00+08:00')}
    } })
  try {
    await flush()
    mounted.state().selectedStrategy = 'theme_lead'; await flush()
    await mounted.state().refresh(); await flush()
    assert.equal(calls, 0)
    mounted.state().selectedStrategy = 'all'; await flush()
    await mounted.state().refresh(); await flush()
    assert.equal(calls, 1)
  } finally { mounted.dispose() }
})

test('a task already published before a newer global round remains its own visible snapshot with return to current', async () => {
  const newer=snapshot('2026-11-19T11:00:00+08:00'), older=snapshot('2026-11-19T10:59:00+08:00')
  publish(newer,'new-all',[publishedRow(1,'600002','较新全局结果',newer.generatedAt)])
  publish(older,'selected-theme',[publishedRow(1,'600001','刚完成指定打法',older.generatedAt)])
  Object.assign(newer,{displayRunId:'new-all'});Object.assign(newer.adaptive.publishedPicks,{strategyId:'all'})
  Object.assign(older,{displayRunId:'selected-theme'});Object.assign(older.adaptive.publishedPicks,{strategyId:'theme_lead',strategyVersion:'1'})
  const oldCatalog = strategyCatalog()
  oldCatalog.items.find(item => item.id === 'theme_lead').version = '1'
  const mounted=mountPicks({GetDisplayedKingPicks:async()=>newer,GetKingPicksStrategies:async()=>oldCatalog,
    StartKingPicksStrategyRefresh:async()=>({task_id:'theme',status:'pending',strategyId:'theme_lead',strategyVersion:'1'}),
    GetKingPicksRefreshTask:async()=>({status:'completed',strategyId:'theme_lead',strategyVersion:'1',resultPersisted:true,publishedRunId:'selected-theme',displayRunId:'new-all'}),
    GetKingPicksSnapshot:async id=>{assert.equal(id,'selected-theme');return{run_id:id,result:older.adaptive}},
  })
  try{
    await flush();const state=mounted.state();state.selectedStrategy='theme_lead'
    await state.refresh();await flush()
    assert.equal(state.viewingHistory,true);assert.equal(state.publication.runId,'selected-theme')
    assert.equal(state.displayedResult.displayRunId,'new-all')
    assert.match(mounted.visibleText(),/正在浏览历史快照.*刚完成指定打法/s)
    state.returnToDisplayed();await flush()
    assert.equal(state.viewingHistory,false);assert.equal(state.publication.runId,'new-all')
  }finally{mounted.dispose()}
})

test('strategy choice applies to the next scan while current published labels and empty channels stay truthful', async () => {
  const saved=snapshot('2026-11-19T10:30:00+08:00')
  const row=publishedRow(1,'600001','双打法样本',saved.generatedAt)
  row.strategyMatches=[{id:'trend_space',name:'趋势空间',version:'1',rank:1,reasons:['趋势理由'],evidence:[{label:'均线',value:20,unit:'元',source:'fixture',sourceTime:saved.generatedAt}]},
    {id:'theme_lead',name:'题材领涨',version:'1',rank:2,reasons:['题材理由'],evidence:[]}]
  publish(saved,'strategy-old',[row]); Object.assign(saved.adaptive.publishedPicks,{strategyId:'all',strategyName:'全部打法',strategyVersion:'1',channels:[
    {id:'trend_space',name:'趋势空间',version:'1',count:1},{id:'countertrend_leader',name:'逆势领涨',version:'1',count:0,reason:'市场环境未满足'},
    {id:'divergence_strength',name:'分歧转强',version:'2',count:0,diagnostics:{candidateCount:10,eligibilityRejectedCount:1,
      missingEvidenceCount:7,patternRejectedCount:2,matchedCount:0,windowReady:false,earliestEligibleAt:'2026-11-19T09:42:00+08:00'},
      exclusions:{'同行数据不足':7}}]})
  const fresh=structuredClone(saved);fresh.generatedAt='2026-11-19T11:00:00+08:00';fresh.adaptive.generatedAt=fresh.generatedAt;fresh.adaptive.run_id='strategy-new';fresh.displayRunId='strategy-new'
  Object.assign(fresh.adaptive.publishedPicks,{runId:'strategy-new',strategyId:'theme_lead',strategyName:'题材领涨'})
  const starts=[]
  const oldCatalog = strategyCatalog()
  Object.assign(oldCatalog.items.find(item => item.id === 'theme_lead'), { name: '题材领涨', version: '1' })
  const mounted=mountPicks({GetDisplayedKingPicks:async()=>saved,GetKingPicksStrategies:async()=>oldCatalog,
    StartKingPicksStrategyRefresh:async(max,id)=>{starts.push([max,id]);return {task_id:'strategy-job',status:'pending',strategyId:id,strategyVersion:'1'}},
    GetKingPicksRefreshTask:async()=>({status:'completed',strategyId:'theme_lead',strategyVersion:'1',result:fresh}),
  })
  try {
    await flush(); const state=mounted.state()
    assert.equal(state.selectedStrategy,'all')
    assert.match(mounted.visibleText(),/趋势空间.*题材理由|趋势理由/s)
    assert.match(mounted.visibleText(),/逆势领涨.*0 只.*市场环境未满足/s)
    assert.match(mounted.visibleText(),/候选 10 只.*公共准入未通过 1 只.*证据不足 7 只.*已评估但条件未满足 2 只/s)
    assert.match(mounted.visibleText(),/分钟窗口最早可评估时间/)
    assert.equal(state.rankedPicks.length,1)
    state.selectedStrategy='theme_lead'; await flush()
    assert.equal(state.publication.strategyId,'all')
    assert.match(mounted.visibleText(),/本轮打法：全部打法/)
    await state.refresh();await flush()
    assert.deepEqual(starts,[[5,'theme_lead']])
    assert.equal(state.publication.strategyId,'theme_lead')
    assert.equal(state.loading,false)
    assert.match(mounted.visibleText(),/本轮打法：题材领涨/)
  }finally{mounted.dispose()}
})

test('imported algorithms require saved-data preview and explicit enabling without changing recommendations', async () => {
  const saved=snapshot('2026-11-19T10:30:00+08:00');publish(saved,'unchanged',[publishedRow(1,'600002','已发布股票',saved.generatedAt)])
  const rule={id:'custom.mine',name:'我的打法',version:'1',ruleFingerprint:'definition-1',enabled:false,builtin:false},calls=[]
  const mounted=mountPicks({GetDisplayedKingPicks:async()=>saved,GetKingPicksStrategies:async()=>({...strategyCatalog([rule]),availableFields:['rewardRisk']}),
    ImportKingPicksStrategy:async definition=>{calls.push('import');assert.equal(definition.id,rule.id);return{strategy:rule}},
    PreviewKingPicksStrategy:async(id,run)=>{calls.push('preview');assert.equal(id,rule.id);assert.equal(run,'unchanged');return{status:'previewed',strategyId:id,sourceRunId:run,previewReceipt:{ruleVersion:'1',fingerprint:'definition-1'},items:[{code:'600099',name:'试跑样本',reasons:['试跑理由']}]}},
    SetKingPicksStrategyEnabled:async(id,enabled,version,fingerprint)=>{calls.push(enabled?'enable':'disable');assert.equal(id,rule.id);assert.equal(version,'1');assert.equal(fingerprint,'definition-1');rule.enabled=enabled;return{strategy:{...rule}}},
  })
  try{
    await flush();const state=mounted.state();state.openCustomScreen()
    state.ruleDraft='{bad';await flush();await state.importRule();assert.ok(state.ruleError);assert.deepEqual(calls,[])
    state.ruleDraft=JSON.stringify({id:rule.id,name:rule.name,version:'1',baseStrategy:'trend_space',conditions:[]});await flush()
    await state.importRule();await flush();assert.deepEqual(calls,['import']);assert.equal(state.importedRule.enabled,false)
    await state.enableRule();assert.deepEqual(calls,['import'])
    await state.previewRule();await flush();assert.deepEqual(calls,['import','preview'])
    assert.match(mounted.visibleText(),/试跑结果.*试跑样本.*试跑理由.*确认启用此算法/s)
    assert.equal(state.publication.runId,'unchanged');assert.deepEqual(state.rankedPicks.map(r=>r.code),['600002'])
    await state.enableRule();await flush();assert.deepEqual(calls,['import','preview','enable'])
    assert.equal(state.importedRule.enabled,true);assert.equal(state.selectedStrategy,'all')
    assert.equal(state.publication.runId,'unchanged')
    state.selectedStrategy=rule.id;await state.disableRule(rule);await flush()
    assert.equal(state.importedRule.enabled,false);assert.equal(state.selectedStrategy,'all')
    assert.deepEqual(calls,['import','preview','enable','disable']);assert.equal(state.publication.runId,'unchanged')
  }finally{mounted.dispose()}
})

const publishedRow = (rank, code, name, sourceTime, price = 10.3) => ({
  rank, code, name, price, sourceTime, source: 'sina', basisLabel: '盘中量价',
  reasons: [`${name}的价格在成交均价之上，短期均线向上`], risk: `${name}跌破本轮支撑则重新评估`,
})

function publish(saved, runId, items) {
  saved.adaptive.run_id = runId
  saved.adaptive.publishedPicks = {
    runId, asOf: saved.generatedAt, publishedAt: saved.generatedAt, version: 'potential-picks-v1', status: 'published', items,
  }
}

test('auction publications replay as saved and heat observations remain outside the formal shortlist', async () => {
  const stamp = '2026-11-24T09:25:02+08:00'
  const saved = snapshot('2026-11-24T09:25:07+08:00')
  const pick = { rank: 1, code: '600001', name: '竞价样本', price: 11.02, sourceTime: stamp,
    source: '行情测试源', basisLabel: '竞价成交价', reasons: ['已核实今日竞价成交金额'], evidence: [
      { label: '竞价成交金额', value: 3400, unit: '万元', source: '行情测试源', sourceTime: stamp },
    ] }
  publish(saved, 'king-0925-test', [pick])
  Object.assign(saved.adaptive.publishedPicks, { scanSlot: '0925', heatWatch: [
    { code: '002242', name: '风向标样本', price: 30, sourceTime: stamp, source: '行情测试源', reasons: ['已触板，观察板块强度'] },
    ...Array.from({ length: 10 }, (_, i) => ({ code: String(600010 + i), name: '热度后排' + i,
      price: 10, sourceTime: stamp, source: '行情测试源', reasons: ['前排之外的热度证据'] })),
  ] })
  const mounted = mountPicks({ GetDisplayedKingPicks: async () => saved })
  try {
    await flush()
    const state = mounted.state()
    assert.match(mounted.visibleText(), /09:25 集合竞价精选.*本轮 1 只.*竞价样本.*已核实今日竞价成交金额.*竞价成交价.*高热度风向标.*风向标样本.*观察板块强度/s)
    assert.match(mounted.text(), /竞价成交金额.*3,400万元/)
    assert.doesNotMatch(mounted.visibleText(), /热度后排9/)
    await mounted.click('查看全部 11 只风向标')
    assert.match(mounted.visibleText(), /热度后排9.*前排之外的热度证据/s)
    await mounted.click('收起风向标')
    assert.doesNotMatch(mounted.visibleText(), /热度后排9/)
    assert.equal(state.isScanHistory({ mode: 'king_0925' }), true)
    state.openRecommendationRecords()
    await flush()
    assert.deepEqual(mounted.ledgerStocks().map(row => row.code), ['600001'])
    state.viewMode = 'adaptive'
    state.result = { ...saved, adaptive: { ...saved.adaptive, publishedPicks: { ...saved.adaptive.publishedPicks, items: [] } } }
    await flush()
    assert.match(mounted.visibleText(), /本轮正式精选为空.*高热度风向标.*风向标样本/s)
  } finally { mounted.dispose() }
})

test('homepage shows the five published rows, shares their order with records, and screens beyond the list', async () => {
  const saved = snapshot('2026-11-16T14:31:14+08:00')
  const stamp = '2026-11-16T14:31:03+08:00'
  const universe = Array.from({length: 9}, (_, i) => {
    const code = String(600001 + i), price = 10 + i / 100
    const limitEntry = { code, status: 'pre_limit', eligible: true, price, limitUp: 11, sessionHigh: price,
      askPrice: price + .01, askVolumeShares: 20000, source: 'quote', sourceTime: stamp,
      bookSource: 'quote', bookSourceTime: stamp, limitSource: 'quote', limitSourceTime: stamp }
    return {code, name: '样本'+i, changePct: 3, limitEntry}
  })
  saved.adaptive.customScreen = { asOf: saved.generatedAt, checkedCount: 10, rows: universe }
  const picks = universe.slice(0, 7).map(row => ({...row, ruleRecommendation: true,
    opportunity: { grade: 'F-A', channel: 'F', limitEntry: row.limitEntry, supports: ['资金和持续趋势均已确认'] } }))
  saved.adaptive.opportunityChannels = { recommendations: picks }
  saved.adaptive.nextDayWatchlist = [{code: '600099', name: '只供研究的股票'},
    { ...universe[3], nextDaySignal: { queue: 'first_board', touchedLimitToday: false, selected: true,
      limitEntry: universe[3].limitEntry, targetSession: '2026-11-17' } }]
  const orderedRows = [5, 0, 6, 4, 1].map((index, slot) =>
    publishedRow(slot + 1, universe[index].code, universe[index].name, stamp, universe[index].limitEntry.price))
  publish(saved, 'king-live-fixture', orderedRows)
  const oldSignals = {runId: 'old-controls', signals: [{code: '600098', name: '旧对照样本', selected: false}]}
  const mounted = mountPicks({
    GetDisplayedKingPicks: async () => saved,
    GetStockKingRecommendationHistory: async () => ({recordsVersion: 'published-picks-v1', items: [oldSignals, saved.adaptive.publishedPicks]}),
  }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    const state = mounted.state()
    const page = mounted.visibleText()
    assert.match(page, /上涨潜力精选/)
    assert.match(page, /首选.*第\s*2\s*名.*第\s*5\s*名/s)
    assert.doesNotMatch(page, /次日观察|目标交易日|只供研究的股票|样本2|样本3|第\s*6\s*名/)
    const codes = state.rankedPicks.map(row => row.code)
    assert.deepEqual(codes, orderedRows.map(row => row.code))
    for (const row of state.rankedPicks) {
      assert.ok(page.includes(row.name))
      assert.ok(row.reasons.length && row.reasons.some(reason => page.includes(reason)))
      assert.ok(row.risk && page.includes(row.risk))
    }
    assert.deepEqual(state.rankedPicks.map(row => page.indexOf(row.name)).sort((a, b) => a - b),
      state.rankedPicks.map(row => page.indexOf(row.name)))
    state.openRecommendationRecords()
    await flush()
    assert.deepEqual(mounted.ledgerStocks().map(row => row.code), codes)
    for (const scope of ['current', 'history']) {
      mounted.ledgerState().recordsScope = scope
      await flush()
      const ledgerPage = mounted.visibleText()
      assert.match(ledgerPage, /首选.*样本5.*第 2 名.*样本0.*第 5 名.*样本1/s)
      assert.doesNotMatch(ledgerPage, /旧对照样本|样本2|样本3/)
      for (const row of orderedRows) assert.ok(ledgerPage.includes(row.reasons[0]) && ledgerPage.includes(row.risk))
    }
    state.viewMode = 'adaptive'
    state.openCustomScreen()
    state.screenDraft = '股价低于20元，涨幅大于2%，卖一量不少于1万股'
    state.applyCustomScreen()
    await flush()
    assert.match(mounted.visibleText(), /匹配 9 只/)
    assert.equal(state.screenMatches.length, 5)
    state.screenPage = 1
    assert.equal(state.screenMatches.length, 4)
    assert.equal(state.screenMatches[3].row.code, '600009')
    state.screenDraft = '未来一定涨停'
    state.applyCustomScreen()
    assert.equal(state.screenResult.status, 'invalid')
    state.openCustomScreen()
    assert.match(state.screenDraft, /^股价低于20元/)
    state.screenDraft = '600009'
    state.applyCustomScreen()
    assert.deepEqual(state.screenMatches.map(match => match.row.code), ['600009'])
    state.screenVisible = false
    state.result = { ...saved, adaptive: {...saved.adaptive, publishedPicks: {...saved.adaptive.publishedPicks, items: []}} }
    await flush()
    assert.doesNotMatch(mounted.visibleText(), /本轮没有合格推荐|次日观察首选|样本|只供研究的股票/)
  } finally { mounted.dispose() }
})

test('premarket, intraday, and closing scans each show their own frozen publication and matching records', async () => {
  const premarket = snapshot('2026-11-17T09:20:00+08:00')
  const morning = snapshot('2026-11-17T10:30:12+08:00')
  const evening = snapshot('2026-11-17T15:30:10+08:00')
  const morningStamp = '2026-11-17T10:29:57+08:00'
  const closeStamp = '2026-11-17T15:00:00+08:00'
  const first = publishedRow(1, '600009', '上午首位样本', morningStamp)
  const second = publishedRow(2, '600010', '上午次位样本', morningStamp, 9.6)
  publish(premarket, 'king-0920-fixture', [
    {...publishedRow(1, '600017', '盘前样本', '2026-11-16T15:00:00+08:00', 18.7), basisLabel: '前收盘量价'},
  ])
  publish(morning, 'king-1030-fixture', [first, second])
  publish(evening, 'king-close-fixture', [
    {...publishedRow(1, '600015', '收盘样本', closeStamp, 20.4), basisLabel: '收盘量价'},
  ])
  const original = JSON.stringify([premarket, morning, evening])
  const mounted = mountPicks({GetDisplayedKingPicks: async () => premarket}, null, Date.parse(premarket.generatedAt))
  const state = mounted.state()
  const assertPublication = async (saved, absent) => {
    await flush()
    const expected = saved.adaptive.publishedPicks.items
    const page = mounted.visibleText()
    assert.doesNotMatch(page, absent)
    assert.match(page, /上涨潜力精选/)
    for (const row of expected) {
      assert.ok(page.includes(row.name) && page.includes(row.code))
      assert.ok(page.includes(row.reasons[0]) && page.includes(row.risk))
      assert.ok(page.includes(row.sourceTime.slice(11, 19)))
    }
    assert.deepEqual(state.rankedPicks.map(row => row.code), expected.map(row => row.code))
    state.openRecommendationRecords()
    await flush()
    assert.deepEqual(mounted.ledgerStocks().map(row => [row.rank, row.code, row.price, row.reasons, row.risk]),
      expected.map(row => [row.rank, row.code, row.price, row.reasons, row.risk]))
    state.viewMode = 'adaptive'
  }
  try {
    await assertPublication(premarket, /次日观察|上午首位样本|收盘样本|第\s*2\s*名/)
    state.result = morning
    await assertPublication(morning, /次日观察|盘前样本|收盘样本|第\s*3\s*名/)
    state.result = evening
    await assertPublication(evening, /上午首位样本|上午次位样本|次日观察|第\s*2\s*名/)
    const emptyPublication = {...evening.adaptive.publishedPicks, items: []}
    for (const publication of [undefined, {...evening.adaptive.publishedPicks, runId: morning.adaptive.run_id},
      {...evening.adaptive.publishedPicks, status: 'unrecorded'}, emptyPublication]) {
      state.result = {...evening, adaptive: {...evening.adaptive, publishedPicks: publication,
        nextDayWatchlist: [{code: '600099', name: '未发布候选'}]}}
      await flush()
      assert.deepEqual(state.rankedPicks, [])
      assert.doesNotMatch(mounted.visibleText(), /收盘样本|上午首位样本|未发布候选/)
      assert.equal(Boolean(state.publication), publication === emptyPublication)
      state.openRecommendationRecords()
      await flush()
      assert.deepEqual(mounted.ledgerStocks(), [])
      state.viewMode = 'adaptive'
    }
    assert.equal(JSON.stringify([premarket, morning, evening]), original)
  } finally { mounted.dispose() }
})

test('first-board candidates show their contemporaneous offer and a sealed theme leader is a benchmark', async () => {
  const saved = snapshot('2026-11-16T14:31:08+08:00')
  const stamp = '2026-11-16T14:31:03+08:00'
  const entry = { eligible: true, status: 'pre_limit', price: 14.95, sessionHigh: 14.99, limitUp: 16.20,
    askPrice: 14.96, askVolumeShares: 5100, bookSource: 'fixture', bookSourceTime: stamp }
  const pick = { code: '000902', name: '板前样本', nextDaySignal: { queue: 'first_board', selected: true,
    targetSession: '2026-11-17', touchedLimitToday: false, referencePrice: 14.95, limitEntry: entry } }
  saved.adaptive.nextDayWatchlist = [pick, { ...pick, code: '600004', name: '缺卖盘样本',
    nextDaySignal: { ...pick.nextDaySignal, limitEntry: { eligible: false } } }]
  saved.adaptive.marketBrief = { version: 'market-brief-v1', asOf: saved.generatedAt, focusStocks: [{
    name: '封板样本', code: '600001', price: 4.36, changePct: 10, sourceTime: stamp, source: 'fixture',
    limitEntry: { eligible: false, status: 'at_limit', limitUp: 4.36 }, status: 'watch',
  }] }
  const mounted = mountPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    mounted.state().viewMode = 'archive'
    await flush()
    const page = mounted.visibleText()
    assert.match(page, /涨停前观察 · 1 只.*板前样本.*观察日 2026-11-17.*当时卖一 ¥14\.96（5100 股）.*当日涨停价 ¥16\.20/s)
    assert.match(page, /题材风向标 · 已触板 1 只/)
    assert.match(page, /本轮推荐 · 未留存发布清单/)
    assert.doesNotMatch(page, /封板样本|缺卖盘样本/)
    assert.match(mounted.text(), /封板样本 600001 · 扫描时已涨停/)
    mounted.state().openRecommendationRecords()
    await flush()
    assert.deepEqual(mounted.ledgerStocks(), [])
  } finally { mounted.dispose() }
})

test('scan archive connects real market-event observations while folding technical modules and preserving historical dates', async () => {
  const saved = snapshot('2026-11-13T10:30:00+08:00')
  saved.adaptive.themeBoard = { status: 'unavailable', themes: [], gaps: ['完整成分未齐'] }
  saved.adaptive.opportunityChannels = { version: 'opportunity-theme-20261113-v1', recommendations: [],
    diagnostics: { researchedCount: 10, failedConditionCounts: { stock_flow_unavailable: 10, sector_flow_unavailable: 10 } } }
  saved.adaptive.marketBrief = { version: 'market-brief-v1', asOf: saved.generatedAt, status: 'observed',
    mainlines: [{ id: 'event-1', name: '事件题材样本', rank: 1, catalyst: '已发布的真实事件线索', source: 'fixture:event',
      eventDate: '2026-11-12', eventSourceTime: '2026-11-12T14:00:00+08:00', status: 'continuation', statusLabel: '昨日题材今日跟踪',
      quoteCoverage: { validCount: 1, expectedCount: 2 }, rankScope: '事件关联股票，非全概念成分排名' }],
    focusStocks: [{ code: '600001', name: '事件关联股票样本', themeName: '事件题材样本', price: 10.5, changePct: 2,
      sourceTime: '2026-11-13T10:29:50+08:00', source: 'fixture:quote', status: 'watch', ruleRecommendation: false,
      reason: '昨日事件关联，今日报价已核验', pending: ['资金与入场位置等待确认'], risks: ['事件延续仍待核验'] }] }
  saved.currentThemeFeedback = { status: 'no_scans', sourceDay: '2026-11-12', asOf: '2026-11-12T15:30:00+08:00', summary: '旧完整题材反馈',
    marketBriefFeedback: { status: 'partial', sourceDay: '2026-11-12', asOf: '2026-11-12T15:30:00+08:00', summary: '上一日重点观察反馈样本',
      rows: [{ code: '600009', name: '昨日观察样本', referencePrice: 10, closePrice: 10.4, changePct: 4, gaps: [] },
        { code: '600008', name: '缺收盘样本', referencePrice: 12, closePrice: null, changePct: null, gaps: ['缺收盘报价'] }] } }
  const before = JSON.stringify(saved)
  const mounted = mountPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    mounted.state().viewMode = 'archive'
    await flush()
    const visible = mounted.visibleText()
    assert.ok(visible.indexOf('今日主线') < visible.indexOf('重点股票'))
    assert.ok(visible.indexOf('重点股票') < visible.indexOf('昨日反馈'))
    assert.match(visible, /昨日题材今日跟踪/)
    assert.match(visible, /事件 2026-11-12 · fixture:event/)
    assert.match(visible, /事件关联股票样本600001/)
    assert.deepEqual(mounted.state().rankedPicks, [])
    assert.match(visible, /本轮推荐 · 未留存发布清单/)
    assert.match(visible, /查看同轮记录/)
    assert.match(visible, /观察 \/ 等待确认/)
    assert.match(visible, /¥10.50/)
    assert.match(visible, /资金与入场位置等待确认/)
    assert.match(visible, /上一日重点观察反馈样本/)
    assert.match(visible, /昨日观察样本.*¥10.00 → ¥10.40.*\+4.00%/s)
    assert.match(visible, /缺收盘样本.*待核验.*未取得.*缺收盘报价/s)
    assert.doesNotMatch(visible, /旧完整题材反馈/)
    assert.doesNotMatch(visible, /题材证据待补齐|资金证据不可用|模型验证精选/)
    assert.match(mounted.text(), /资金证据不可用/)
    assert.match(mounted.text(), /非全概念成分排名/)
    assert.equal(mounted.state().adaptivePicks.length, 0)
    mounted.setNow(Date.parse('2026-11-13T10:31:00+08:00'))
    await mounted.runTimer(1000)
    assert.match(mounted.visibleText(), /历史参考价 · 行情已过期/)
    assert.doesNotMatch(mounted.visibleText(), /源时间在30秒内/)
    mounted.state().moreDetailsOpen = true
    await flush()
    assert.match(mounted.visibleText(), /资金证据不可用/)
    assert.match(mounted.visibleText(), /自动学习/)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('post-close feedback arrives on a saved-result poll without requesting a new scan', async () => {
  const saved = snapshot('2026-11-13T10:30:00+08:00')
  let feedback = { status: 'no_history', summary: '等待今日收盘核验', asOf: '2026-11-13T10:30:00+08:00' }
  let scans = 0
  const mounted = mountPicks({ GetDisplayedKingPicks: async () => ({ ...saved, currentThemeFeedback: feedback }),
    StartKingPicksRefresh: async () => { scans++; throw new Error('feedback read must not scan') } }, null, Date.parse(saved.generatedAt))
  try {
    mounted.state().viewMode = 'archive'
    await flush()
    assert.match(mounted.visibleText(), /等待今日收盘核验/)
    mounted.setNow(Date.parse('2026-11-13T15:35:00+08:00'))
    feedback = { status: 'reviewed', asOf: '2026-11-13T15:31:00+08:00', sourceDay: '2026-11-13', summary: '已核验今日题材兑现结果' }
    await mounted.runTimer(30000)
    assert.match(mounted.visibleText(), /已核验今日题材兑现结果/)
    assert.equal(mounted.state().themeFeedback.available, true)
    assert.equal(mounted.state().result.generatedAt, saved.generatedAt)
    assert.equal(scans, 0)
  } finally { mounted.dispose() }
})

test('theme-first page renders main themes, core stocks and feedback in order without changing old snapshots', async () => {
  const saved = snapshot('2026-11-13T10:30:00+08:00')
  const theme = { id: 'BK001', name: '题材测试主线', rank: 1, leaderRank: 1, stage: '持续', selected: true,
    heatScore: .8, changePct: 2.3, breadthPct: 70, relativeStrengthPct: 1.2, amountSharePct: 4.5,
    feedbackPenalty: .04, sourceTime: '2026-11-13T10:29:50+08:00', coverage: { complete: true, expectedCount: 10, validCount: 10 } }
  saved.adaptive.themeBoard = { status: 'observed', source: 'fixture:concept', sourceTime: theme.sourceTime, themes: [theme] }
  saved.adaptive.themeFeedback = { status: 'reviewed', sourceDay: '2026-11-11', asOf: '2026-11-11T15:30:00+08:00', summary: '冻结历史反馈', themes: [] }
  saved.currentThemeFeedback = { status: 'partial', sourceDay: '2026-11-12', asOf: '2026-11-12T15:30:00+08:00', summary: '最新收盘反馈',
    themes: [{ id: 'BK001', name: '题材测试主线', continuation: 'weakened', meanObservationChangePct: -.5, selectedMeanChangePct: null,
      memberCount: 10, observedCount: 8, positiveMemberPct: 25, attributions: [{ code: 'weak', label: '题材后续走弱' }] },
      { id: 'BK002', name: '候选样本题材', status: 'sample_only', scope: 'candidate_observations', scopeLabel: '已冻结候选样本（非全题材）',
        continuation: 'unknown', observedCount: 3, memberCount: 4, meanObservationChangePct: 1.1, attributions: [] }],
    adjustments: { BK001: .04 }, missedLeaders: [{ themeId: 'BK001', code: '600002', name: '对照强股样本', researched: false, observationChangePct: 3.1 }] }
  const pick = { code: '600001', name: '主线核心样本', referencePrice: 10, quote: { source: 'fixture', price: 10, source_time: theme.sourceTime },
    opportunity: { version: 'opportunity-theme-20261113-v1', channel: 'F', grade: 'F-A', theme } }
  saved.adaptive.opportunityChannels = { version: pick.opportunity.version, recommendations: [pick], observations: [] }
  const before = JSON.stringify(saved)
  const mounted = mountPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    mounted.state().viewMode = 'archive'
    await flush()
    const visible = mounted.visibleText()
    assert.ok(visible.indexOf('今日主线') < visible.indexOf('重点股票'))
    assert.ok(visible.indexOf('重点股票') < visible.indexOf('昨日反馈'))
    assert.match(visible, /题材测试主线/)
    assert.match(visible, /fixture:concept/)
    assert.match(visible, /70.0%/)
    assert.match(visible, /主线核心样本/)
    assert.match(visible, /题材内第 1/)
    assert.match(visible, /最新收盘反馈/)
    assert.doesNotMatch(visible, /冻结历史反馈/)
    assert.match(mounted.text(), /首轮入选组变化未取得/)
    assert.match(mounted.text(), /题材后续走弱/)
    assert.match(mounted.text(), /已冻结候选样本（非全题材）/)
    assert.match(mounted.text(), /候选样本平均变化/)
    assert.match(mounted.text(), /样本观察/)
    assert.match(mounted.text(), /对照强股样本/)
    assert.match(mounted.text(), /已留对照，未深研/)
    mounted.state().viewingHistory = true
    await flush()
    assert.match(mounted.visibleText(), /历史主线 · 当时判断/)
    assert.match(mounted.visibleText(), /冻结历史反馈/)
    assert.doesNotMatch(mounted.visibleText(), /最新收盘反馈/)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})
const researchSnapshot = (generatedAt, { latent = [], continuation = [], source = 'scheduled' } = {}) => ({
  ...snapshot(generatedAt, source),
  adaptive: { ...snapshot(generatedAt, source).adaptive,
    recommendationPolicy: { version: 'primary-admission-v1' },
    nextDayWatchlist: latent, nextDayContinuationWatchlist: continuation,
  },
})
const zhengyuObservation = () => ({ code: '603089', name: '正裕工业', referencePrice: 15,
  nextDaySignal: { queue: 'continuation', score: 90, signalSession: '2026-10-23', targetSession: '2026-10-26',
    reasons: ['已触板延续线索'], gaps: ['仅在展开详情后显示的待确认条件'] } })

test('current model readiness explains an old empty snapshot without changing its frozen evidence', async () => {
  const saved = researchSnapshot('2026-10-26T10:30:00+08:00')
  saved.currentPrimaryReadiness = { modelUsableNow: false, progressKnown: true, progressFresh: true, countsAsOf: '2026-10-26T15:30:00+08:00', minimumSignalDaysForAnyTraining: 156, progress: { validSamples: 0, validSampleDays: 0 } }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse('2026-10-26T15:35:00+08:00'))
  try {
    await flush()
    assert.match(mounted.visibleText(), /模型验证精选 · 等待模型验证/)
    assert.match(mounted.visibleText(), /当前 · T\+1模型准备中/)
    assert.match(mounted.visibleText(), /有效样本 0 条.*156/s)
    assert.equal(mounted.state().result.generatedAt, saved.generatedAt)
    assert.equal(mounted.state().adaptive.primaryReadiness, undefined)
    assert.doesNotMatch(mounted.visibleText(), /冷启动研究对照 ·/)
  } finally { mounted.dispose() }
})

test('cold-start controls are visible separately from formal recommendations and show actual publication eligibility', async () => {
  const saved = researchSnapshot('2026-10-26T10:30:00+08:00')
  saved.adaptive.primaryReadiness = { modelUsableNow: false, progressKnown: false, minimumSignalDaysForAnyTraining: 156 }
  saved.adaptive.coldStartResearch = { coldStartControlCount: 1, evidenceEligibleCount: 1, entryPlanReadyCount: 1, recordingMode: 'official_frozen', trainingEligibleCount: 1, trainingControlCount: 1,
    items: [{ code: '600001', name: '研究样本', minimumPrice: 9.95, maximumPrice: 10.15, invalidationPrice: 9.5, expiresAt: '2026-10-26T10:35:00+08:00', trainingEligible: true }] }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse('2026-10-26T10:31:00+08:00'))
  try {
    await flush()
    assert.match(mounted.visibleText(), /数量未知/)
    assert.match(mounted.visibleText(), /冷启动研究对照 · 1 只 · 未构成正式推荐/)
    assert.match(mounted.visibleText(), /研究样本 600001.*保存时研究区间 ¥9.95–10.15/s)
    assert.match(mounted.visibleText(), /训练资格 1 条.*对照 1 条/s)
    assert.equal(mounted.state().adaptivePicks.length, 0)
  } finally { mounted.dispose() }
})

const earlyOpportunity = () => ({ code: '600001', name: '早期启动样本', referencePrice: 10.1,
  quote: { price: 10.1, source: 'tencent', source_time: '2026-10-28T10:29:55+08:00' },
  opportunity: { channel: 'E', grade: 'E-A', rankScore: 82, supports: ['价格方向突变，短时量能增加'],
    missing: 'VWAP与板块同步尚未确认', counterEvidence: [], invalidation: ['回落并持续无法收复开盘价'],
    firstDetectionAt: '2026-10-28T10:29:00+08:00', firstDetectionPrice: 10, triggerAt: null,
    buyWindow: { status: 'observed', askPrice: 10.1, sourceTime: '2026-10-28T10:29:55+08:00' } } })

const flowOpportunity = () => {
  const pick = earlyOpportunity()
  const common = { status: 'observed', horizonMinutes: 30, provider: 'eastmoney', source: 'eastmoney:fund-minute',
    asOf: '2026-10-28T10:29:00+08:00', windowStart: '2026-10-28T09:59:00+08:00' }
  pick.name = '资金趋势样本'
  Object.assign(pick.opportunity, { version: 'opportunity-flow-20261103-v1', channel: 'F', grade: 'F-A',
    rankScore: null, rankingComposite: .675, supports: ['完整30分钟资金与趋势已核验'], missing: [],
    metrics: { entryRiskAtr: 1.25, structuralLow30m: 9.7, netReturn30mPct: 1.2, pathEfficiency30m: .65 },
    flowEvidence: { stock: { ...common, metrics: { netFlowCny: 2500000, netFlowRatio: .05, positiveMinuteFraction: .8 } },
      sector: { ...common, sector: { name: '测试行业' }, coverage: { totalPeers: 10, usablePeers: 8, fraction: .8, excludedSelf: true },
        metrics: { netFlowCny: 6000000, netFlowRatio: .03, positiveMemberFraction: .75, top1PositiveContribution: .25 } } },
    rankingComponents: { entryRiskAtr: { rawValue: 1.25, rankValue: 1.25, percentile: .6, weight: .2, direction: 'lower', peerUnit: 'stock', peerCount: 8 } },
  })
  return pick
}

test('zero opportunities explain total fund evidence failure and do not promote three-minute collection counts', async () => {
  const saved = researchSnapshot('2026-11-03T14:55:00+08:00')
  saved.adaptive.opportunityChannels = { version: 'opportunity-flow-20261103-v1', recommendations: [], observations: [],
    diagnostics: { researchedCount: 306, recommendationCount: 0,
      failedConditionCounts: { stock_flow_unavailable: 306, sector_flow_unavailable: 306 } } }
  saved.adaptive.dataQuality = { fundFlowArchive: { status: 'unavailable', reason: 'TimeoutError' },
    fundCollection: { requested: 4792, returned: 533, usable: 521, unfinished: 4259 },
    stageMissingReasons: { fund_evidence: 'provider_failed_or_stage_deadline_exhausted' } }
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    const text = mounted.visibleText()
    assert.match(text, /资金证据不可用.*本轮无法完成资金筛选/s)
    assert.match(text, /已研究 306 只.*个股资金窗口可核验 0 \/ 306.*板块资金窗口可核验 0 \/ 306/s)
    assert.match(text, /资金归档失败：归档超时/)
    assert.match(text, /资金采集尚有 4259 只未完成/)
    assert.match(text, /资金采集返回 533 \/ 4792/)
    assert.match(text, /3分钟基础资金指标可用 521 只，不代表30分钟完整证据/)
    assert.doesNotMatch(text, /本轮没有通过资金、30分钟持续趋势与入场位置检查/)
    assert.equal(mounted.state().opportunities.cards.length, 0)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('zero opportunities with fully verified fund windows retain the genuine unmet-conditions explanation', async () => {
  const saved = researchSnapshot('2026-11-03T14:55:00+08:00')
  saved.adaptive.opportunityChannels = { version: 'opportunity-flow-20261103-v1', recommendations: [], observations: [],
    diagnostics: { researchedCount: 20, recommendationCount: 0, failedConditionCounts: { '个股_net_flow_not_positive': 20 } } }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    const text = mounted.visibleText()
    assert.match(text, /资金证据检查已完成.*本轮没有同时满足资金方向、持续趋势与入场位置条件/s)
    assert.match(text, /个股资金窗口可核验 20 \/ 20/)
    assert.doesNotMatch(text, /资金证据不可用|本轮无法完成资金筛选/)
    assert.equal(mounted.state().opportunities.cards.length, 0)
  } finally { mounted.dispose() }
})

test('early opportunity renders before the research lists and unready model with its unconfirmed evidence visible', async () => {
  const saved = researchSnapshot('2026-10-28T10:30:00+08:00', { continuation: [zhengyuObservation()] })
  saved.adaptive.opportunityChannels = { version: 'opportunity-v1', recommendations: [earlyOpportunity()], observations: [] }
  saved.adaptive.primaryReadiness = { modelUsableNow: false, progressKnown: false }
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse('2026-10-28T10:30:00+08:00'))
  try {
    await flush()
    const text = mounted.visibleText()
    assert.match(text, /机会精选 · 历史 E \/ M 规则/)
    assert.match(text, /早期启动样本600001E-A · 历史早期启动/)
    assert.match(text, /旧版规则记录 · 未按当前资金策略核验/)
    assert.match(text, /价格方向突变，短时量能增加/)
    assert.match(text, /VWAP与板块同步尚未确认/)
    assert.match(text, /回落并持续无法收复开盘价/)
    assert.match(text, /当日新买通常不能当日卖出/)
    assert.ok(text.indexOf('早期启动样本') < text.indexOf('研究观察 · 不计入主推荐'))
    assert.ok(text.indexOf('早期启动样本') < text.indexOf('模型验证精选 · 等待模型验证'))
    assert.equal(mounted.state().adaptivePicks.length, 0, 'independent opportunities cannot become validated model selections')
    assert.equal(refresh.readDisplayedPicks(mounted.storage).adaptive.opportunityChannels.recommendations[0].code, '600001')
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('expired opportunity quotes stay visible as historical evidence and failed refreshes preserve the cards', async () => {
  const saved = researchSnapshot('2026-10-28T10:30:00+08:00')
  saved.adaptive.opportunityChannels = { version: 'opportunity-flow-20261103-v1', recommendations: [flowOpportunity()] }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved,
    StartKingPicksRefresh: async () => { throw new Error('报价服务暂不可用') },
  }, null, Date.parse('2026-10-28T10:30:00+08:00'))
  try {
    await flush()
    assert.match(mounted.visibleText(), /源时间在30秒内/)
    mounted.setNow(Date.parse('2026-10-28T10:30:26+08:00'))
    await mounted.runTimer(1000)
    assert.match(mounted.visibleText(), /资金趋势样本/)
    assert.match(mounted.visibleText(), /历史参考价 · 行情已过期/)
    assert.doesNotMatch(mounted.visibleText(), /源时间在30秒内/)
    await mounted.state().refresh(); await flush()
    assert.match(mounted.visibleText(), /报价服务暂不可用/)
    assert.match(mounted.visibleText(), /资金趋势样本/)
    assert.equal(refresh.readDisplayedPicks(mounted.storage).adaptive.opportunityChannels.recommendations.length, 1)
  } finally { mounted.dispose() }
})

test('the complete page renders current flow amounts, real coverage, source windows and transparent ranking without rewriting evidence', async () => {
  const saved = researchSnapshot('2026-10-28T10:30:00+08:00')
  saved.adaptive.opportunityChannels = { version: 'opportunity-flow-20261103-v1', recommendations: [flowOpportunity()], observations: [] }
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse('2026-10-28T10:30:00+08:00'))
  try {
    await flush()
    const visible = mounted.visibleText(), all = mounted.text()
    assert.match(visible, /机会精选 · 资金与持续趋势/)
    assert.match(visible, /资金趋势样本600001F-A · 资金与持续趋势/)
    assert.match(visible, /个股30分钟净额250\.00 万元 · 净额\/成交额 5\.00%/)
    assert.match(visible, /板块30分钟净额测试行业 · 600\.00 万元 · 净额\/成交额 3\.00%/)
    assert.match(visible, /板块资金覆盖8 \/ 10 只 · 80\.0%（剔除自身）/)
    assert.match(visible, /净流入分钟占比 80\.0%/)
    assert.match(visible, /距结构低点 1\.25 ATR/)
    assert.match(all, /个股资金源时东方财富.*09:59:00.*10:29:00/s)
    assert.match(all, /等权排序指标0\.675（0—1）/)
    assert.match(all, /原值 1\.2500 · 越低排序越优 · 分位 0\.600 · 权重 20%/)
    assert.doesNotMatch(visible, /早期启动 \/ 主升确认|E-A 或 M-A/)
    assert.equal(mounted.state().opportunities.cards[0].current, true)
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('unselected qualified opportunities keep their real grades alongside B and C observations', async () => {
  const saved = researchSnapshot('2026-10-28T10:30:00+08:00')
  const observations = ['E-A', 'M-A', 'B', 'C'].map((grade, index) => ({ ...earlyOpportunity(),
    code: `60000${index + 2}`, name: `保留等级${index + 1}`,
    opportunity: { ...earlyOpportunity().opportunity, grade, channel: grade === 'M-A' ? 'M' : 'E' } }))
  saved.adaptive.opportunityChannels = { recommendations: [earlyOpportunity()], observations }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse('2026-10-28T10:30:01+08:00'))
  try {
    await flush()
    assert.match(mounted.visibleText(), /其他机会与待确认线索 · 4 只/)
    assert.doesNotMatch(mounted.text(), /B \/ C 待确认线索/)
    for (const row of observations) assert.ok(mounted.text().includes(`${row.name} ${row.code} · ${row.opportunity.grade}`))
    assert.equal(mounted.state().opportunities.cards.length, 1)
    assert.equal(mounted.state().adaptivePicks.length, 0)
  } finally { mounted.dispose() }
})

test('opportunity scan history retains E/M grades and does not backfill model-selected counts', async () => {
  const saved = researchSnapshot('2026-10-28T10:30:00+08:00')
  saved.adaptive.opportunityChannels = { recommendations: [earlyOpportunity()] }
  const historyItem = { run_id: 'opportunity-run', mode: 'king_1030', result: saved.adaptive }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved, GetKingPicksHistory: async () => ({ items: [historyItem] }) }, null, Date.parse('2026-10-28T10:30:01+08:00'))
  try {
    await flush()
    await mounted.state().openHistory(); await flush()
    assert.match(mounted.visibleText(), /机会精选 · 1 只 · 保存时研究等级/)
    mounted.state().restoreHistory(historyItem)
    await flush()
    assert.match(mounted.visibleText(), /历史快照 · 未做当前核验/)
    assert.match(mounted.visibleText(), /早期启动样本/)
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.equal(mounted.state().viewingHistory, true)
  } finally { mounted.dispose() }
})

test('large opportunity observation lists show ten initially and expand without changing saved decisions', async () => {
  let saved = researchSnapshot('2026-10-28T10:30:00+08:00')
  const observations = Array.from({ length: 300 }, (_, index) => ({ ...earlyOpportunity(),
    code: String(600002 + index), name: `观察队列样本${index + 1}`,
    opportunity: { ...earlyOpportunity().opportunity, grade: ['E-A', 'M-A', 'B', 'C'][index % 4] } }))
  saved.adaptive.opportunityChannels = { recommendations: [earlyOpportunity()], observations }
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse('2026-10-28T10:30:01+08:00'))
  try {
    await flush()
    assert.match(mounted.visibleText(), /其他机会与待确认线索 · 300 只/)
    assert.match(mounted.text(), /当前展示 10 \/ 300 只/)
    assert.match(mounted.text(), /查看全部 300 条/)
    assert.ok(mounted.text().includes('观察队列样本10 600011 · M-A'))
    assert.ok(!mounted.text().includes('观察队列样本11 600012'))
    assert.equal(mounted.state().visibleOpportunityObservations.length, 10)
    mounted.state().toggleOpportunityObservations(); await flush()
    assert.match(mounted.text(), /当前展示 300 \/ 300 只/)
    assert.ok(mounted.text().includes('观察队列样本300 600301 · C'))
    assert.match(mounted.text(), /收起至前10条/)
    mounted.state().toggleOpportunityObservations(); await flush()
    assert.equal(mounted.state().visibleOpportunityObservations.length, 10)
    assert.equal(JSON.stringify(saved), before)
    assert.equal(mounted.state().opportunities.cards.length, 1)
    assert.equal(mounted.state().adaptivePicks.length, 0)
    mounted.state().toggleOpportunityObservations(); await flush()
    saved = { ...saved, generatedAt: '2026-10-28T10:31:00+08:00',
      adaptive: { ...saved.adaptive, generatedAt: '2026-10-28T10:31:00+08:00' } }
    await mounted.runTimer(30000)
    assert.equal(mounted.state().showAllOpportunityObservations, false, 'a newly saved scan starts with a bounded list')
    assert.equal(mounted.state().visibleOpportunityObservations.length, 10)
  } finally { mounted.dispose() }
})

// Research diagnostics remain available in the dedicated scan archive.
function mountDetailedPicks(...args) {
  const mounted = mountPicks(...args)
  mounted.state().viewMode = 'archive'
  mounted.state().moreDetailsOpen = true
  return mounted
}

// Exercise the real setup, template, and KeepAlive lifecycle without a browser
// or Wails. Every timer, including those used by the imported utilities, is
// controlled here so unresolved bridge calls cannot keep the test runner alive.
function mountPicks(api = {}, cached = null, now = null, stored = new Map()) {
  const timers = new Map()
  let nextTimer = 0, instance, ledgerInstance, ledgerStocks = []
  const clock = {
    setTimeout: (callback, delay) => { const id = ++nextTimer; timers.set(id, { callback, delay }); return id },
    clearTimeout: id => timers.delete(id),
  }
  const storage = {
    getItem: key => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
    removeItem: key => stored.delete(key),
  }
  if (cached) refresh.saveDisplayedPicks(storage, cached)
  const bridge = {
    GetDisplayedKingPicks: async () => latestSnapshot(),
    GetEngineStatus: async () => ({ ready: true, state: 'ready' }),
    GetStockKingBackgroundStatus: async () => ({ status: 'idle' }),
    GetStockKingBackgroundLearning: async () => true,
    GetStockKingAutoRecommendations: async () => true,
    GetStockKingRecordQuotes: async () => ({quotes: {}}),
    StartKingPicksRefresh: async () => { throw new Error('opening the page must not start a scan') },
    GetKingPicksRefreshTask: async () => { throw new Error('no task should require polling') },
    ...api,
  }
  const child = { render: () => null }
  const modules = {
    // Native filter inputs have no DOM in this renderer. The tests change
    // their backing refs directly and exercise the real record watchers.
    vue: {...vue, vModelSelect: {}, vModelText: {}},
    'vue-router': { useRouter: () => ({ push() {} }) },
    'naive-ui': { useMessage: () => ({ success() {}, warning() {}, error() {} }) },
    '../../wailsjs/go/main/App': bridge,
    '../utils/symbol': { toResearchCode: value => value },
    './PickIndicatorEvidence.vue': child,
    './PicksLedger.vue': {
      props: ['mode', 'displayedStocks'],
      setup: props => () => { if (props.mode === 'records') ledgerStocks = props.displayedStocks; return null },
    },
    '../utils/learningStatus.mjs': learningStatus,
    '../utils/recommendationQuality.mjs': recommendationQuality,
    '../utils/pickExplain.mjs': pickExplain,
    '../utils/pickLedger.mjs': pickLedger,
    '../utils/premarket.mjs': premarket,
    '../utils/opportunityDisplay.mjs': opportunityDisplay,
    '../utils/themeDisplay.mjs': themeDisplay,
    '../utils/customStockScreen.mjs': customStockScreen,
    '../utils/picksStrategyCatalog.mjs': picksStrategyCatalog,
    '../utils/picksRefresh.mjs': {
      ...refresh,
      createPicksRefreshController: options => refresh.createPicksRefreshController({ ...options, setTimer: clock.setTimeout, clearTimer: clock.clearTimeout }),
    },
    '../utils/recordRead.mjs': {
      ...recordRead,
      withRecordReadTimeout: (request, timeoutMs) => recordRead.withRecordReadTimeout(request, timeoutMs, clock),
    },
  }
  const imports = code => code.replace(/^import\s+(.+?)\s+from\s+['"](.+?)['"];?$/gm,
    (_, bindings, path) => `const ${bindings.replace(/\bas\b/g, ':')} = modules[${JSON.stringify(path)}]`)
  const componentDate = now === null ? Date : class extends Date {
    constructor(...args) { super(...(args.length ? args : [now])) }
    static now() { return now }
  }
  const componentTags = new Set()
  function loadView(filename, onRender) {
    const {descriptor} = parse(readFileSync(new URL('../components/' + filename, import.meta.url), 'utf8'))
    for (const match of descriptor.template.content.matchAll(/<(n-[\w-]+)/g)) componentTags.add(match[1])
    const script = compileScript(descriptor, {id: 'picks-display-test'})
    const view = new Function('modules', 'window', 'document', 'setTimeout', 'clearTimeout', 'Date', imports(script.content).replace('export default', 'return'))(
      modules, {localStorage: storage}, {visibilityState: 'visible'}, clock.setTimeout, clock.clearTimeout, componentDate)
    const template = compileTemplate({source: descriptor.template.content, filename, id: 'picks-display-test', compilerOptions: {bindingMetadata: script.bindings}})
    assert.deepEqual(template.errors, [])
    const render = new Function('modules', imports(template.code).replace('export function render', 'return function render'))(modules)
    view.render = function (...args) { onRender(vue.getCurrentInstance()); return render.apply(this, args) }
    return view
  }
  if (api.GetStockKingRecommendationHistory) {
    modules['./PicksLedger.vue'] = loadView('PicksLedger.vue', vm => {
      ledgerInstance = vm
      ledgerStocks = vm.props.displayedStocks
    })
  }
  const component = loadView('KingPicks.vue', vm => { instance = vm })

  const node = (type, text = '') => ({ type, text, props: {}, style: {}, children: [], parent: null })
  const detach = child => {
    if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
    child.parent = null
  }
  const renderer = vue.createRenderer({
    createElement: type => node(type), createText: text => node('text', text), createComment: text => node('comment', text),
    insert(child, parent, anchor = null) { detach(child); child.parent = parent; const index = anchor ? parent.children.indexOf(anchor) : -1; parent.children.splice(index < 0 ? parent.children.length : index, 0, child) },
    remove: detach,
    setElementText(element, text) { element.text = text; element.children = [] },
    setText(element, text) { element.text = text },
    patchProp(element, key, _old, value) { element.props[key] = value },
    parentNode: element => element.parent,
    nextSibling: element => element.parent?.children[element.parent.children.indexOf(element) + 1] ?? null,
  })
  const active = vue.ref(true)
  const root = node('root')
  const app = renderer.createApp({ setup: () => () => vue.h(vue.KeepAlive, null, { default: () => active.value ? vue.h(component) : null }) })
  const passthrough = { props: ['show'], setup: (props, { slots }) => () => props.show === false ? null : vue.h('div', slots.default?.()) }
  const spin = { setup: (_, { slots }) => () => vue.h('div', slots.default?.()) }
  const card = { setup: (_, { slots }) => () => vue.h('div', [slots.header?.(), slots.default?.(), slots.footer?.()]) }
  const tabPane = { props: ['tab'], setup: (props, { slots }) => () => vue.h('div', [props.tab, slots.default?.()]) }
  for (const name of componentTags) app.component(name, name === 'n-spin' ? spin : name === 'n-card' ? card : name === 'n-tab-pane' ? tabPane : passthrough)
  app.mount(root)
  const textOf = element => element.type === 'comment' || element.style.display === 'none' ? '' : `${element.text}${element.children.map(textOf).join('')}`
  // Unlike textContent, a closed native <details> exposes only its first
  // <summary>. Use this for assertions about what users see without clicking.
  const visibleTextOf = element => {
    if (element.type === 'comment' || element.style.display === 'none') return ''
    const children = element.type === 'details' && !element.props.open && element.props.open !== ''
      ? [element.children.find(child => child.type === 'summary')].filter(Boolean) : element.children
    return `${element.text}${children.map(visibleTextOf).join('')}`
  }
  function findNode(element, predicate) {
    if (predicate(element)) return element
    for (const child of element.children) {
      const found = findNode(child, predicate)
      if (found) return found
    }
    return null
  }
  return {
    active, timers, storage,
    state: () => instance.setupState,
    ledgerStocks: () => ledgerStocks,
    ledgerState: () => ledgerInstance.setupState,
    setNow(value) { now = value },
    text: () => textOf(root),
    visibleText: () => visibleTextOf(root),
    async click(text) {
      const button = findNode(root, el => typeof el.props.onClick === 'function' && visibleTextOf(el).trim() === text)
      assert.ok(button, 'missing action ' + text)
      assert.ok(!button.props.disabled, 'disabled action ' + text)
      await button.props.onClick()
      await flush()
    },
    options(label) {
      const select = findNode(root, el => el.type === 'select' && el.props['aria-label'] === label)
      assert.ok(select, 'missing selector ' + label)
      return select.children.filter(el => el.type === 'option').map(el => el.props.value)
    },
    async runTimer(delay) {
      const timer = [...timers].find(([, item]) => item.delay === delay)
      assert.ok(timer, `expected a ${delay} ms timer`)
      timers.delete(timer[0]); timer[1].callback(); await flush()
    },
    dispose: () => { app.unmount(); timers.clear() },
  }
}

test('an old cached recommendation stays out of the visible result while the latest saved recommendation is loading', async () => {
  const pending = deferred(), cached = oldSnapshot()
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: () => pending.promise }, cached)
  try {
    await flush()
    assert.equal(mounted.state().restoring, true)
    assert.equal(mounted.state().result.generatedAt, '')
    assert.equal(mounted.state().displayedResult.generatedAt, cached.generatedAt)
    assert.match(mounted.text(), /正在读取最新已完成的推荐/)
    assert.ok(!mounted.text().includes(cached.generatedAt))
    pending.resolve(latestSnapshot()); await flush()
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().result.generatedAt, latestSnapshot().generatedAt)
    assert.ok(mounted.text().includes(latestSnapshot().generatedAt))
  } finally { pending.resolve(null); mounted.dispose() }
})

test('a newer saved server recommendation replaces an older manually generated cache', async () => {
  const mounted = mountDetailedPicks({}, oldSnapshot())
  try {
    await flush()
    assert.equal(mounted.state().result.generatedAt, latestSnapshot().generatedAt)
    assert.equal(mounted.state().result.displaySource, 'scheduled')
    assert.equal(refresh.readDisplayedPicks(mounted.storage).generatedAt, latestSnapshot().generatedAt)
  } finally { mounted.dispose() }
})

test('auction plans are visible before minute bars exist, age out at 09:35, and retain their separate saved lane', async () => {
  const saved = snapshot('2026-10-16T09:22:00+08:00')
  saved.adaptive.premarketAssessment = { decisionAt: saved.generatedAt, sessionDate: '2026-10-16', baselineAsOf: '2026-10-15', expiresAt: '2026-10-16T09:35:00+08:00', phaseLabel: '集合竞价·不可撤单阶段', researchedCount: 5 }
  saved.adaptive.premarketCandidates = [{ code: '600001', name: '竞价预案样本', price: 10, referencePriceKind: 'previous_close', quoteStatus: 'missing', planStatus: 'overnight_plan', baselineAsOf: '2026-10-15', baselineSource: '昨夜日线', triggerPrice: 10.2, support: 9.5, triggerCondition: '价格在支撑上方承接', invalidCondition: '跌破支撑失效' }]
  saved.adaptive.recommendationPolicy = { version: 'primary-admission-v1' }
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, oldSnapshot(), Date.parse('2026-10-16T09:22:01+08:00'))
  try {
    await flush()
    assert.equal(mounted.state().premarketView.current, true)
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.match(mounted.text(), /集合竞价 \/ 开盘预案 · 1 只/)
    assert.match(mounted.text(), /竞价预案样本/)
    assert.match(mounted.text(), /昨夜基准 2026-10-15/)
    assert.match(mounted.text(), /昨收基准价/)
    assert.match(mounted.text(), /未匹配委托/)
    assert.doesNotMatch(mounted.text(), /主推荐 0 只|缺少当日分钟|旧版候选 · 0/)
    assert.equal(refresh.readDisplayedPicks(mounted.storage).adaptive.premarketCandidates.length, 1)
    mounted.setNow(Date.parse('2026-10-16T09:35:00+08:00'))
    await mounted.runTimer(1000)
    assert.equal(mounted.state().premarketView.historical, true)
    assert.match(mounted.text(), /历史集合竞价 \/ 开盘预案/)
    assert.match(mounted.text(), /不是当前交易指示/)
    assert.match(mounted.text(), /历史快照 · 未做当前核验/)
    assert.match(mounted.text(), /主推荐 0 只/)
    assert.equal(JSON.stringify(saved), before, 'display expiry must not mutate saved evidence')
  } finally { mounted.dispose() }
})

test('the actual page leaves the primary list empty when only research or rejected candidates exist', async () => {
  const saved = latestSnapshot()
  saved.adaptive.recommendationPolicy = { version: 'primary-admission-v1' }
  saved.adaptive.primaryObjective = 'morning_signal_to_same_session_close'
  saved.adaptive.candidates = [{ code: '600001', name: 'Rejected', primaryAdmission: { eligible: false } }]
  saved.adaptive.nextDayWatchlist = [{ code: '600002', name: 'Research only', nextDaySignal: { queue: 'first_board', score: 95 } }]
  saved.adaptive.nextDayContinuationWatchlist = [{ code: '600003', name: 'Continuation', nextDaySignal: { queue: 'continuation', score: 99 } }]
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved })
  try {
    await flush()
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.equal(mounted.state().savedRecommendations.saved, 0)
    assert.equal(mounted.state().nextDayWatchlist.length, 1)
    const text = mounted.text()
    assert.match(text, /主推荐 0 只/)
    assert.match(text, /缺数据或条件不满足时保持空榜/)
    assert.match(text, /首次推荐参考价到当日收盘/)
    assert.match(text, /T\+1持有风险单独评估/)
    assert.ok(text.indexOf('主推荐 0 只') < text.indexOf('研究观察 · 不计入主推荐'))
    assert.equal(JSON.stringify(saved), before, 'display cannot rewrite old evidence or eligibility')
  } finally { mounted.dispose() }
})

test('saved polling preserves a persisted first anchor and exposes invalidation without restoring the old candidate', async () => {
  const firstTime = '2026-10-13T09:40:00+08:00'
  const pick = { code: '600001', name: 'Anchored', primaryAdmission: { eligible: true }, firstReferenceTime: firstTime, firstReferencePrice: 10, referencePrice: 10.4, currentSignalState: 'new' }
  let saved = latestSnapshot()
  saved.adaptive = { ...saved.adaptive, recommendationPolicy: { version: 'primary-admission-v1' }, primaryObjective: 'morning_signal_to_same_session_close', candidates: [pick] }
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved })
  try {
    await flush()
    assert.equal(mounted.state().adaptiveCards[0].pick.firstReferencePrice, 10)
    saved = { ...snapshot('2026-10-13T11:00:00+08:00'), adaptive: { ...saved.adaptive, candidates: [{ ...pick, referencePrice: 11, currentSignalState: 'continuing' }] } }
    await mounted.runTimer(30000)
    assert.equal(mounted.state().adaptiveCards[0].pick.firstReferenceTime, firstTime)
    assert.equal(mounted.state().adaptiveCards[0].pick.firstReferencePrice, 10)
    assert.equal(mounted.state().adaptiveCards[0].pick.referencePrice, 11)
    assert.match(mounted.text(), /首次主推荐/)
    saved = { ...snapshot('2026-10-13T11:10:00+08:00'), adaptive: { ...saved.adaptive, candidates: [], invalidatedCandidates: [{ ...pick, currentSignalState: 'invalidated', primaryAdmission: { eligible: false, missingReasons: ['F_source_missing_stale_or_misaligned'], reasons: ['sector_resonance_not_confirmed'] } }] } }
    await mounted.runTimer(30000)
    assert.equal(mounted.state().adaptiveCards.length, 0)
    assert.equal(mounted.state().invalidatedPicks[0].firstReferenceTime, firstTime)
    assert.match(mounted.text(), /已失效/)
    assert.match(mounted.text(), /板块共振尚未确认/)
    assert.match(mounted.text(), /资金数据缺失、已过期或未与分钟窗口对齐/)
    assert.doesNotMatch(mounted.text(), /sector_resonance_not_confirmed|F_source_missing_stale_or_misaligned/)
    assert.equal(refresh.readDisplayedPicks(mounted.storage).adaptive.invalidatedCandidates[0].firstReferencePrice, 10)
  } finally { mounted.dispose() }
})

test('legacy candidates show their saved version without inventing admission or first-reference evidence', async () => {
  const saved = latestSnapshot()
  saved.adaptive.candidates = [{ code: '600001', name: 'Legacy', referencePrice: 15, decision_at: saved.generatedAt }]
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved })
  try {
    await flush()
    assert.equal(mounted.state().adaptivePicks.length, 1)
    assert.match(mounted.text(), /旧版候选/)
    assert.match(mounted.text(), /首次主推荐 时间未知/)
    assert.match(mounted.text(), /参考价未记录/)
    assert.equal(mounted.state().adaptivePicks[0].firstReferencePrice, undefined)
  } finally { mounted.dispose() }
})

test('returning to the keep-alive route reads the latest saved recommendation without launching a new scan', async () => {
  let reads = 0, scans = 0
  const first = oldSnapshot(), latest = latestSnapshot(), returnRead = deferred()
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: () => ++reads === 1 ? Promise.resolve(first) : returnRead.promise,
    StartKingPicksRefresh: async () => { scans++; throw new Error('unexpected scan') },
  })
  try {
    await flush()
    assert.equal(reads, 1)
    mounted.active.value = false; await flush()
    assert.equal(mounted.timers.size, 0)
    mounted.active.value = true; await flush()
    assert.equal(reads, 2)
    assert.equal(mounted.state().restoring, true)
    assert.ok(!mounted.text().includes(first.generatedAt))
    returnRead.resolve(latest); await flush()
    assert.equal(mounted.state().result.generatedAt, latest.generatedAt)
    assert.equal(scans, 0)
  } finally { returnRead.resolve(null); mounted.dispose() }
})

test('reentering the keep-alive route starts a fresh read instead of sharing an older background poll', async () => {
  const oldPoll = deferred(), reentryRead = deferred()
  let reads = 0
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: () => {
    reads++
    return reads === 1 ? Promise.resolve(oldSnapshot()) : reads === 2 ? oldPoll.promise : reentryRead.promise
  } })
  try {
    await flush()
    await mounted.runTimer(30000)
    assert.equal(reads, 2)
    mounted.active.value = false; await flush()
    mounted.active.value = true; await flush()
    assert.equal(reads, 3, 'returning must query again even when an old read has not replied')
    assert.equal(mounted.state().restoring, true)
    const outdated = snapshot('2026-10-13T09:40:00+08:00')
    oldPoll.resolve(outdated); await flush()
    assert.equal(mounted.state().restoring, true, 'the detached request must not remove the loading state')
    assert.ok(!mounted.text().includes(outdated.generatedAt))
    const duplicateRead = mounted.state().restoreDisplayed(); await flush()
    assert.equal(reads, 3, 'the detached request must not clear the current read promise')
    reentryRead.resolve(latestSnapshot()); await duplicateRead; await flush()
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().result.generatedAt, latestSnapshot().generatedAt)
  } finally { oldPoll.resolve(null); reentryRead.resolve(null); mounted.dispose() }
})

test('leaving during the initial read and reopening also verifies a fresh saved result', async () => {
  const initialRead = deferred(), reentryRead = deferred()
  let reads = 0
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: () => ++reads === 1 ? initialRead.promise : reentryRead.promise }, oldSnapshot())
  try {
    await flush()
    mounted.active.value = false; await flush()
    mounted.active.value = true; await flush()
    assert.equal(reads, 2)
    initialRead.resolve(oldSnapshot()); await flush()
    assert.equal(mounted.state().restoring, true)
    assert.ok(!mounted.text().includes(oldSnapshot().generatedAt))
    reentryRead.resolve(latestSnapshot()); await flush()
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().result.generatedAt, latestSnapshot().generatedAt)
  } finally { initialRead.resolve(null); reentryRead.resolve(null); mounted.dispose() }
})

test('background saved-result polling picks up a newer scheduled recommendation', async () => {
  let saved = oldSnapshot(), reads = 0, scans = 0
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: async () => { reads++; return saved },
    StartKingPicksRefresh: async () => { scans++; throw new Error('unexpected scan') },
  })
  try {
    await flush()
    assert.equal(reads, 1)
    saved = latestSnapshot()
    await mounted.runTimer(30000)
    assert.equal(reads, 2)
    assert.equal(mounted.state().result.generatedAt, saved.generatedAt)
    assert.equal(scans, 0)
  } finally { mounted.dispose() }
})

test('background polling updates both saved research queues inside the expanded details without launching a scan', async () => {
  let saved = researchSnapshot('2026-10-23T09:40:00+08:00'), reads = 0, scans = 0
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: async () => { reads++; return saved },
    StartKingPicksRefresh: async () => { scans++; throw new Error('unexpected scan') },
  }, null, Date.parse('2026-10-23T09:56:00+08:00'))
  try {
    await flush()
    assert.doesNotMatch(mounted.visibleText(), /正裕工业|潜伏观察样本/)
    saved = researchSnapshot('2026-10-23T09:55:00+08:00', {
      latent: [{ code: '600001', name: '潜伏观察样本', nextDaySignal: { queue: 'first_board', score: 85 } }],
      continuation: [zhengyuObservation()],
    })
    await mounted.runTimer(30000)
    assert.equal(reads, 2)
    assert.equal(scans, 0)
    assert.match(mounted.visibleText(), /正裕工业603089/)
    assert.match(mounted.visibleText(), /潜伏观察样本600001/)
    assert.match(mounted.visibleText(), /研究观察 · 不计入主推荐（潜伏 1 只 \/ 延续 1 只）/)
    assert.match(mounted.visibleText(), /主推荐 0 只/)
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.equal(mounted.state().savedRecommendations.saved, 0)
    assert.match(mounted.text(), /仅在展开详情后显示的待确认条件/)
    assert.doesNotMatch(mounted.visibleText(), /仅在展开详情后显示的待确认条件/, 'visibility checks must ignore collapsed evidence')
    assert.equal(refresh.readDisplayedPicks(mounted.storage).adaptive.nextDayContinuationWatchlist[0].code, '603089')
  } finally { mounted.dispose() }
})

test('a completed manual refresh replaces the displayed background research lists and persists the replacement', async () => {
  const scheduled = researchSnapshot('2026-10-23T09:55:00+08:00', {
    latent: [{ code: '600001', name: '旧潜伏观察', nextDaySignal: { queue: 'first_board', score: 85 } }],
    continuation: [zhengyuObservation()],
  })
  const manual = researchSnapshot('2026-10-23T10:00:00+08:00', { source: 'manual',
    continuation: [{ code: '600002', name: '手动延续观察', nextDaySignal: { queue: 'continuation', score: 88 } }],
  })
  const scan = deferred()
  let scans = 0
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: async () => scheduled,
    StartKingPicksRefresh: () => { scans++; return scan.promise },
  }, null, Date.parse('2026-10-23T10:00:00+08:00'))
  try {
    await flush()
    assert.match(mounted.visibleText(), /正裕工业/)
    const refreshPromise = mounted.state().refresh(); await flush()
    assert.equal(scans, 1)
    assert.match(mounted.visibleText(), /正裕工业/, 'keep the saved list until the replacement completes')
    scan.resolve({ task_id: 'manual-research', status: 'completed', result: manual })
    await refreshPromise; await flush()
    assert.match(mounted.visibleText(), /手动延续观察600002/)
    assert.doesNotMatch(mounted.visibleText(), /正裕工业|旧潜伏观察/)
    assert.equal(mounted.state().nextDayWatchlist.length, 0)
    assert.deepEqual(mounted.state().nextDayContinuationWatchlist.map(pick => pick.code), ['600002'])
    assert.equal(mounted.state().adaptivePicks.length, 0)
    const cached = refresh.readDisplayedPicks(mounted.storage)
    assert.equal(cached.displaySource, 'manual')
    assert.deepEqual(cached.adaptive.nextDayWatchlist, [])
    assert.deepEqual(cached.adaptive.nextDayContinuationWatchlist.map(pick => pick.code), ['600002'])
  } finally { scan.resolve(null); mounted.dispose() }
})

test('completed task receipt loads its saved display and the manual read button never launches another scan', async () => {
  const fresh = { ...latestSnapshot(), displayRunId: 'receipt-view', displayEvidenceMode: 'summary' }
  let reads = 0, scans = 0
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: async () => ++reads === 1 ? oldSnapshot() : fresh,
    StartKingPicksRefresh: async () => { scans++; return { task_id: 'receipt-task', status: 'pending' } },
    GetKingPicksRefreshTask: async () => ({ task_id: 'receipt-task', status: 'completed', result: null,
      resultPersisted: true, displayRunId: fresh.displayRunId, displayGeneratedAt: fresh.generatedAt }),
  })
  try {
    await flush()
    await mounted.state().refresh(); await flush()
    assert.equal(scans, 1)
    assert.equal(reads, 2)
    assert.equal(mounted.state().result.displayRunId, 'receipt-view')
    assert.match(mounted.visibleText(), /读取已保存结果/)
    assert.match(mounted.visibleText(), /当前展示证据摘要；完整研究证据保留在原始扫描记录中/)
    assert.equal(mounted.state().loading, false)
    await mounted.state().restoreDisplayed(); await flush()
    assert.equal(reads, 3)
    assert.equal(scans, 1)
  } finally { mounted.dispose() }
})

test('partial historical recovery is visible until the next completed reconciliation and is not cached', async () => {
  let recovering = true
  const saved = latestSnapshot()
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => recovering ? { ...saved,
    displayRecovery: { status: 'recovering_history', remainingHeaders: 6, message: '正在分批核对历史完成记录，当前已保存结果继续展示。' } } : saved })
  try {
    await flush()
    assert.match(mounted.visibleText(), /尚未确认是否为最新结果；还有 6 条历史记录待核对/)
    assert.equal(refresh.readDisplayedPicks(mounted.storage).displayRecovery, undefined)
    recovering = false
    await mounted.state().restoreDisplayed(); await flush()
    assert.doesNotMatch(mounted.visibleText(), /历史记录待核对/)
    assert.equal(mounted.state().result.generatedAt, saved.generatedAt)
  } finally { mounted.dispose() }
})

test('summary explanation distinguishes omitted evidence from missing original records', async () => {
  const saved = latestSnapshot()
  const summary = { code: '600001', name: '摘要样本', displayEvidenceMode: 'summary', scoreVersion: 'stockking-v1.2',
    selectionReasons: ['历史线索'], riskReasons: ['本轮准入未满足'],
    primaryAdmission: { eligible: false, missingReasons: ['资金方向尚未确认'] } }
  saved.displayEvidenceMode = 'summary'
  saved.adaptive.evidenceInsufficient = [summary]
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved })
  try {
    await flush()
    mounted.state().showWhy(summary, true); await flush()
    const text = mounted.visibleText()
    assert.match(text, /当前为准入摘要/)
    assert.match(text, /指标明细未随本页摘要加载/)
    assert.match(text, /来源附件未随本页摘要加载/)
    assert.match(text, /行情来源 摘要未提供来源字段/)
    assert.doesNotMatch(text, /该快照未保留来源|未取得指标记录|行情来源 未取得/)
    assert.doesNotMatch(text, /Early|DistributionRisk/)
    mounted.state().showWhy({ code: '600002', name: '简要摘要', displayEvidenceMode: 'summary' }, true)
    await flush()
    assert.match(mounted.visibleText(), /摘要未提供逻辑版本/)
    assert.match(mounted.visibleText(), /摘要未列出具体线索/)
    assert.doesNotMatch(mounted.visibleText(), /旧记录未保存结构化证据链|旧记录未保存具体入选理由/)
  } finally { mounted.dispose() }
})

test('a late background read cannot restore research observations removed by a manual refresh with the same timestamp', async () => {
  const generatedAt = '2026-10-23T10:00:00+08:00'
  const delayedRead = deferred()
  const scheduled = researchSnapshot('2026-10-23T09:55:00+08:00', { continuation: [zhengyuObservation()] })
  const manual = researchSnapshot(generatedAt, { source: 'manual' })
  let reads = 0
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: () => ++reads === 1 ? Promise.resolve(scheduled) : delayedRead.promise,
    StartKingPicksRefresh: async () => ({ task_id: 'manual-empty-research', status: 'completed', result: manual }),
  }, null, Date.parse(generatedAt))
  try {
    await flush()
    assert.match(mounted.visibleText(), /正裕工业/)
    await mounted.runTimer(30000)
    assert.equal(reads, 2)
    await mounted.state().refresh(); await flush()
    assert.doesNotMatch(mounted.visibleText(), /正裕工业/)
    delayedRead.resolve(researchSnapshot(generatedAt, { continuation: [zhengyuObservation()] })); await flush()
    assert.doesNotMatch(mounted.visibleText(), /正裕工业/)
    assert.match(mounted.visibleText(), /研究观察 0 只（潜伏 0 \/ 延续 0）/)
    assert.equal(mounted.state().nextDayContinuationWatchlist.length, 0)
    assert.equal(mounted.state().result.displaySource, 'manual')
    assert.deepEqual(refresh.readDisplayedPicks(mounted.storage).adaptive.nextDayContinuationWatchlist, [])
    assert.equal(mounted.state().restoreError, '')
  } finally { delayedRead.resolve(null); mounted.dispose() }
})

test('a saved-result read started before a successful manual scan cannot overwrite that scan', async () => {
  const delayedRead = deferred(), manual = snapshot(latestSnapshot().generatedAt, 'manual')
  manual.adaptive.scanId = 'fresh-manual'
  let reads = 0
  const mounted = mountDetailedPicks({
    GetDisplayedKingPicks: () => ++reads === 1 ? Promise.resolve(oldSnapshot()) : delayedRead.promise,
    StartKingPicksRefresh: async () => ({ task_id: 'manual-1', status: 'completed', result: manual }),
  })
  try {
    await flush()
    await mounted.runTimer(30000)
    assert.equal(reads, 2)
    await mounted.state().refresh(); await flush()
    assert.equal(mounted.state().result.adaptive.scanId, 'fresh-manual')
    // Seconds-resolution timestamps can tie, so the in-flight read must also
    // be invalidated by the successful manual refresh, not just by date order.
    delayedRead.resolve({ ...latestSnapshot(), adaptive: { ...latestSnapshot().adaptive, scanId: 'earlier-saved' } })
    await flush()
    assert.equal(mounted.state().result.adaptive.scanId, 'fresh-manual')
    assert.equal(refresh.readDisplayedPicks(mounted.storage).adaptive.scanId, 'fresh-manual')
    assert.equal(mounted.state().restoreError, '')
  } finally { delayedRead.resolve(null); mounted.dispose() }
})

test('a failed saved-result read shows the cached recommendation with an explicit fallback notice', async () => {
  const cached = oldSnapshot()
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => { throw new Error('bridge unavailable') } }, cached)
  try {
    await flush()
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().result.generatedAt, cached.generatedAt)
    assert.match(mounted.state().restoreError, /bridge unavailable/)
    assert.match(mounted.text(), /最新推荐读取失败/)
    assert.match(mounted.text(), /当前显示上次保存的推荐，尚未确认是否最新/)
  } finally { mounted.dispose() }
})

test('a server history-reconciliation error labels its saved result as fallback without persisting the error', async () => {
  const cached = oldSnapshot()
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => ({ ...cached, displaySyncError: 'history database unavailable' }) }, cached)
  try {
    await flush()
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().result.generatedAt, cached.generatedAt)
    assert.match(mounted.state().restoreError, /history database unavailable/)
    assert.match(mounted.text(), /当前显示上次保存的推荐，尚未确认是否最新/)
    assert.equal(refresh.readDisplayedPicks(mounted.storage).displaySyncError, undefined)
  } finally { mounted.dispose() }
})

test('an unanswered saved-result read times out, permits retry, and ignores its late reply', async () => {
  const pending = deferred(), cached = oldSnapshot()
  let reads = 0
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: () => ++reads === 1 ? pending.promise : Promise.resolve(latestSnapshot()) }, cached)
  try {
    await flush()
    await mounted.runTimer(50000)
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().result.generatedAt, cached.generatedAt)
    assert.match(mounted.state().restoreError, /记录读取超时/)
    mounted.state().restoring = true
    await mounted.state().restoreDisplayed(); await flush()
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().restoreError, '')
    assert.equal(mounted.state().result.generatedAt, latestSnapshot().generatedAt)
    pending.resolve(cached); await flush()
    assert.equal(mounted.state().result.generatedAt, latestSnapshot().generatedAt)
  } finally { pending.resolve(null); mounted.dispose() }
})

test('daily cards render their own evidence and T+1 objective while minute readiness remains separate', async () => {
  const saved = snapshot('2026-10-16T14:35:00+08:00')
  const daily = { code: '600001', name: '日线独立样本', referencePrice: 12.2, baselineAsOf: '2026-10-15', baselineSource: 'verified daily fixture',
    decision_at: saved.generatedAt, dailySignal: { taskId: 'daily_structure_to_next_session', firstReferenceTime: '2026-10-16T10:30:00+08:00', firstReferencePrice: 11.8, currentSignalState: 'continued' },
    dailyProfileDecision: { regular: { entryEligible: true, label: '均衡' }, conservative: { entryEligible: false } },
    support: 11, resistance: 15, structureRewardRisk: 2.33, biasMa5Pct: 1.1, atrExtension: .6,
    selectionReasons: ['已完成日K显示MA5大于MA10和MA20'], risks: ['持有至下一交易日的隔夜风险'], dataGaps: ['市场广度缺失，保持未知'],
    indicatorEvidence: [{ key: 'ma5', value: 12.07, unit: '元', source: 'fixture daily source', asOf: '2026-10-15', status: 'observed' }],
    eventAssessment: { coverage: { financials: true, forecast: true, unlock: true }, unlock14dPct: 0 },
    earlyScore: 99, finalScore: 99, prediction: { probability: .99 } }
  Object.assign(saved.adaptive, { primarySelectionMode: 'daily_conditional', primaryObjective: 'daily_structure_to_next_session',
    recommendationPolicy: { version: 'minute-contract' }, candidates: [daily], scoreVersion: 'stockking-v1.2-rules',
    profileCandidates: { regular: [daily], conservative: [] },
    dailyAssessment: { count: 1, dailyUsableCount: 30, quoteUsableCount: 25, eventCoveragePassedCount: 12, researchedCount: 306,
      message: '日线条件推荐1只', excludedCounts: { daily_uptrend_not_confirmed: 11 } },
    admissionDiagnostics: { summary: '分钟主推荐0只', checks: [{ key: 'history', label: '20日同刻分钟基准', passed: 0, blocked: 306, total: 306 }],
      evidenceAndRiskPassed: 0, modelAdmissionPassed: 0, selected: 0 },
    historyPreparation: { message: '历史准备进行中', baselineClock: '2026-10-16T10:30:00+08:00' },
    morningReadiness: { message: '上午模型尚在准备', queues: [] } })
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    assert.equal(mounted.state().isDailyPrimary, true)
    assert.equal(mounted.state().adaptivePicks.length, 1)
    assert.match(mounted.text(), /日线条件推荐 · 1 只/)
    assert.match(mounted.text(), /稳健 · 财务与回撤/)
    assert.match(mounted.text(), /均衡 · 趋势与买点/)
    assert.match(mounted.text(), /激进 · 突破与延续/)
    assert.match(mounted.text(), /日线独立样本/)
    assert.match(mounted.text(), /首次日线推荐 2026\/10\/16 10:30:00/)
    assert.match(mounted.text(), /首次参考价 ¥11.80/)
    assert.match(mounted.text(), /持续跟踪/)
    assert.match(mounted.text(), /下一交易日（T\+1）/)
    assert.match(mounted.text(), /verified daily fixture/)
    assert.match(mounted.text(), /市场广度缺失，保持未知/)
    assert.match(mounted.text(), /分钟增强准备情况/)
    assert.match(mounted.text(), /历史同刻核验时点：2026\/10\/16 10:30:00/)
    assert.ok(!mounted.text().includes('分钟主推荐0只'))
    assert.ok(!mounted.text().includes('最终主推荐 0 只'))
    assert.ok(!mounted.text().includes('Early / MainRise'))
    assert.ok(!mounted.text().includes('规则排序 99'))
    assert.ok(!mounted.text().includes('主升概率'))
    assert.equal(mounted.state().dailyIndicators(daily)[0].value, '12.07元')
    assert.equal(mounted.state().dailyIndicators(daily)[0].source, 'fixture daily source')
    mounted.state().precisionProfile = 'conservative'; await flush()
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.match(mounted.state().primaryEmptyMessage, /日线条件推荐0只（稳健档）/)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('an empty daily result explains daily gates instead of substituting the minute blockers', async () => {
  const saved = snapshot('2026-10-16T14:35:00+08:00')
  Object.assign(saved.adaptive, { primarySelectionMode: 'daily_conditional', primaryObjective: 'daily_structure_to_next_session', candidates: [],
    dailyAssessment: { count: 0, message: '日线报价与风险条件未满足', excludedCounts: { quote_or_provider_price_limits_unverified: 4 } },
    admissionDiagnostics: { summary: '全部分钟缺证据', checks: [], evidenceAndRiskPassed: 0, modelAdmissionPassed: 0, selected: 0 } })
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    assert.match(mounted.text(), /日线报价与风险条件未满足/)
    assert.match(mounted.text(), /报价或涨跌停价未核验：4 只/)
    assert.ok(!mounted.text().includes('全部分钟缺证据'))
    assert.ok(!mounted.text().includes('最终主推荐 0 只'))
  } finally { mounted.dispose() }
})

for (const formalCount of [0, 1]) test(`new daily observations stay separate with ${formalCount} formal picks`, async () => {
  const saved = snapshot('2026-10-22T10:41:49+08:00')
  const observation = { code: '600001', name: '独立日线观察样本', status: 'daily_observation', observationOnly: true,
    entryEligible: false, referencePrice: 12.2, decision_at: saved.generatedAt, dailySignal: { taskId: 'daily_structure_to_next_session', observationOnly: true },
    dailyProfileDecision: { regular: { entryEligible: false, label: '均衡' } },
    dataGaps: ['市场广度缺失', '板块资金尚未确认'], indicatorEvidence: [] }
  const formal = { code: '600002', name: '正式分钟样本', primaryAdmission: { eligible: true }, referencePrice: 15 }
  Object.assign(saved.adaptive, { primarySelectionMode: formalCount ? 'mixed_intraday_and_daily_observation' : 'daily_observation',
    recommendationPolicy: { version: 'v4' }, primaryObjective: 'morning_signal_to_same_session_close',
    candidates: formalCount ? [formal] : [], profileCandidates: { regular: formalCount ? [formal] : [], conservative: [] },
    dailyCandidates: [observation], dailyProfileCandidates: { regular: [observation], conservative: [] },
    dailyAssessment: { message: '日线观察1只，正式准入仍待核验' },
    dailyRejectionLedger: [{ code: '600003', state: 'observation_below_top_n' }],
    admissionDiagnostics: { summary: formalCount ? '正式主榜已独立核验' : '市场与分钟证据不齐，本轮空榜', checks: [], selected: formalCount },
    marketEmotionPanel: { source: 'fixture', decisionAssessment: { available: false }, gaps: ['全市场数据未齐'] } })
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    assert.equal(mounted.state().isDailyPrimary, false)
    assert.equal(mounted.state().adaptivePicks.length, formalCount)
    assert.equal(mounted.state().dailyPicks.length, 1)
    assert.match(mounted.text(), new RegExp(`模型验证精选 · ${formalCount} 只通过准入`))
    assert.match(mounted.text(), /日线观察 · 1 只 · 不计入主推荐/)
    assert.match(mounted.text(), /独立日线观察样本/)
    assert.match(mounted.text(), /本轮日线观察 2026\/10\/22 10:41:49/)
    assert.match(mounted.text(), /本轮参考价 ¥12.20/)
    assert.ok(!mounted.text().includes('首次日线观察'))
    assert.match(mounted.text(), /均衡档观察合格但未入前列 1 只/)
    assert.match(mounted.text(), /市场广度缺失；板块资金尚未确认/)
    assert.match(mounted.text(), /全市场数据未齐/)
    assert.ok(!mounted.text().includes('日线条件推荐'))
    if (!formalCount) assert.match(mounted.text(), /市场与分钟证据不齐，本轮空榜/)
    mounted.state().precisionProfile = 'conservative'; await flush()
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.equal(mounted.state().dailyPicks.length, 0)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('pending history diagnostics explain session warmup without calling it missing history', async () => {
  const saved = snapshot('2026-10-22T13:01:40+08:00')
  Object.assign(saved.adaptive, { recommendationPolicy: { version: 'primary-evidence-20261015-v2' },
    admissionDiagnostics: { version: 'primary-diagnostics-v2', status: 'session_warmup',
      checks: [{ key: 'history', label: '20日同刻量价基准', passed: 0, blocked: 0, pending: 6, total: 6,
        action: '后台补齐缺失交易日并核验历史分钟数据' }],
      evidenceAndRiskPassed: 0, modelAdmissionPassed: 0, selected: 0,
      summary: '6只正在等待开盘后的完整分钟窗口，不能据此判定历史缺失。' } })
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    assert.match(mounted.text(), /0 \/ 6 只通过/)
    assert.match(mounted.text(), /6 只待核验：等待当前完整分钟窗口形成，不计为历史缺失/)
    assert.ok(!mounted.text().includes('后台补齐缺失交易日并核验历史分钟数据'))
    assert.equal(mounted.state().adaptivePicks.length, 0)
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('verified weak breadth displays reduced budget warnings while observations stay outside the main list', async () => {
  const saved = snapshot('2026-10-22T13:01:40+08:00')
  const breadth = { available: true, passed: true, status: 'observed_weak', marketRiskState: 'weak', advancingPct: 16.72 }
  const observation = { code: '600001', name: '弱市日线观察', status: 'daily_observation', observationOnly: true,
    version: 'king-daily-primary-v5', entryEligible: false, formalEligible: false, selected: false,
    dailySignal: { taskId: 'daily_structure_to_next_session', observationOnly: true, selected: false },
    referencePrice: 12.2, marketBreadth: breadth, indicatorEvidence: [] }
  const formal = { code: '600002', name: '满足个股条件的样本', primaryAdmission: { eligible: true,
    marketRiskState: 'weak', warnings: ['verified_weak_market_reduced_risk_budget'] }, referencePrice: 15, plannedWeight: .2 }
  Object.assign(saved.adaptive, { primarySelectionMode: 'mixed_intraday_and_daily_observation',
    recommendationPolicy: { version: 'primary-evidence-20261015-v2' }, candidates: [formal],
    profileCandidates: { regular: [formal] }, dailyCandidates: [observation], dailyProfileCandidates: { regular: [observation] },
    dailyAssessment: { version: 'king-daily-primary-v5', count: 1, marketBreadth: breadth },
    portfolioPolicy: { totalExposureCap: .5, plannedExposure: .2, cashWeight: .8 },
    marketEmotionPanel: { source: 'fixture', asOf: saved.generatedAt, evaluatedAt: saved.generatedAt,
      decisionAssessment: breadth, features: { advancing_pct: 16.72 } } })
  const before = JSON.stringify(saved)
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    assert.equal(mounted.state().adaptivePicks.length, 1)
    assert.equal(mounted.state().dailyPicks.length, 1)
    assert.match(mounted.text(), /已核验市场偏弱/)
    assert.match(mounted.text(), /执行弱市减半总风险预算/)
    assert.match(mounted.text(), /日线观察 · 1 只 · 不计入主推荐/)
    assert.ok(!mounted.text().includes('触发主榜限制'))
    assert.ok(!mounted.text().includes('暂停新增主推荐'))
    assert.equal(JSON.stringify(saved), before)
  } finally { mounted.dispose() }
})

test('new daily observation cards do not borrow historical first references when this round is missing', async () => {
  const saved = snapshot('2026-10-22T10:41:49+08:00')
  const observation = { code: '600001', name: '缺本轮参考', status: 'daily_observation', observationOnly: true,
    dailySignal: { taskId: 'daily_structure_to_next_session', firstReferenceTime: '2026-10-21T09:40:00+08:00', firstReferencePrice: 99 } }
  Object.assign(saved.adaptive, { primarySelectionMode: 'daily_observation', candidates: [], dailyCandidates: [observation] })
  const mounted = mountDetailedPicks({ GetDisplayedKingPicks: async () => saved }, null, Date.parse(saved.generatedAt))
  try {
    await flush()
    assert.match(mounted.text(), /本轮日线观察 未记录/)
    assert.match(mounted.text(), /本轮参考价未记录/)
    assert.ok(!mounted.text().includes('首次日线观察'))
    assert.ok(!mounted.text().includes('¥99.00'))
  } finally { mounted.dispose() }
})


test('opening a record restores its archived run without borrowing the current brief', async () => {
  const current = latestSnapshot()
  current.marketBrief = { focusStocks: [{ code: '600002', name: '今日股票' }] }
  publish(current, 'current-run', [publishedRow(1, '600001', '当期推荐', current.generatedAt)])
  const old = oldSnapshot()
  publish(old, 'archived-1', [publishedRow(1, '600099', '原发布首选', old.generatedAt)])
  const prior = old.adaptive
  const mounted = mountPicks({ GetDisplayedKingPicks: async () => current,
    GetKingPicksSnapshot: async id => ({ run_id: id, mode: 'king_live', result: prior }) })
  try {
    await flush()
    const state = mounted.state()
    state.openRecommendationRecords()
    await state.openRecordSnapshot('archived-1')
    assert.equal(state.viewingHistory, true)
    assert.equal(state.recordsRunId, 'archived-1')
    assert.equal(state.marketBrief.supplied, false)
    assert.match(mounted.visibleText(), /原发布首选/)
    assert.doesNotMatch(mounted.visibleText(), /当期推荐/)
    state.openRecommendationRecords()
    await flush()
    assert.deepEqual(mounted.ledgerStocks(), prior.publishedPicks.items)
    state.returnToDisplayed()
    assert.deepEqual(state.result, current)
  } finally { mounted.dispose() }
})

test('history and settings are directly accessible and returning to picks restores the newest published scan', async () => {
  let current = snapshot('2026-11-18T10:30:00+08:00')
  publish(current, 'scheduled-am',
    [publishedRow(1, '600001', '上午推荐', '2026-11-18T10:30:00+08:00')])
  const old = snapshot('2026-11-17T10:30:00+08:00')
  publish(old, 'old-published',
    [publishedRow(1, '600002', '历史推荐样本', '2026-11-17T10:30:00+08:00')])
  const queries = []
  const mounted = mountPicks({
    GetDisplayedKingPicks: async () => current,
    GetStockKingRecommendationHistory: async (...args) => {
      queries.push(args)
      return {recordsVersion: 'published-picks-v1', items: [old.adaptive.publishedPicks]}
    },
    GetKingPicksSnapshot: async id => ({run_id:id, mode:'king_live', result:old.adaptive}),
  })
  try {
    await flush()
    assert.match(mounted.visibleText(), /历史推荐记录/)
    assert.match(mounted.visibleText(), /自动推荐/)
    assert.match(mounted.visibleText(), /自动学习/)
    const state = mounted.state()
    state.openRecommendationHistory()
    await flush()
    assert.equal(mounted.ledgerState().recordsScope, 'history')
    assert.equal(queries.at(-1)[4], '')
    await state.openRecordSnapshot('old-published')
    await flush()
    assert.match(mounted.visibleText(), /历史推荐样本/)
    current = snapshot('2026-11-18T14:55:00+08:00')
    publish(current, 'scheduled-pm',
      [publishedRow(1, '600003', '尾盘新推荐', '2026-11-18T14:55:00+08:00')])
    state.showCurrentPicks()
    await flush()
    assert.equal(state.viewingHistory, false)
    assert.equal(state.publication.runId, 'scheduled-pm')
    assert.match(mounted.visibleText(), /尾盘新推荐/)
    assert.doesNotMatch(mounted.visibleText(), /历史推荐样本/)
    state.openRecommendationRecords()
    await flush()
    assert.equal(mounted.ledgerState().recordsScope, 'current')
    assert.deepEqual(mounted.ledgerStocks(), current.adaptive.publishedPicks.items)
  } finally { mounted.dispose() }
})

test('manual refresh can complete while the initial saved-display read is still pending', async () => {
  const slowRead = deferred()
  const fresh = snapshot('2026-11-18T14:50:00+08:00', 'manual')
  publish(fresh, 'clicked-during-load', [publishedRow(1, '600001', '手动完成推荐', fresh.generatedAt)])
  let starts = 0, reads = 0
  const mounted = mountPicks({
    GetDisplayedKingPicks: () => ++reads === 1 ? slowRead.promise : Promise.resolve(fresh),
    StartKingPicksRefresh: async () => { starts++; return {task_id:'new-click',status:'pending'} },
    GetKingPicksRefreshTask: async () => ({task_id:'new-click',status:'completed',resultPersisted:true,
      displayRunId:'clicked-during-load',displayGeneratedAt:fresh.generatedAt}),
  })
  try {
    await flush()
    assert.equal(mounted.state().restoring, true)
    await mounted.state().refresh()
    await flush()
    assert.equal(starts, 1)
    assert.equal(mounted.state().restoring, false)
    assert.equal(mounted.state().loading, false)
    assert.match(mounted.visibleText(), /手动完成推荐/)
    slowRead.resolve(oldSnapshot())
    await flush()
    assert.equal(mounted.state().publication.runId, 'clicked-during-load')
  } finally { slowRead.resolve(null); mounted.dispose() }
})
