<script setup>
import { computed, inject, onActivated, onBeforeMount, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Follow, GetEngineStatus, GetKingPicks, GetKingPicksHistory, GetKingPicksSnapshot, GetDisplayedKingPicks, StartKingPicksRefresh, GetKingPicksRefreshTask, GetStockKingBackgroundLearning, GetStockKingBackgroundStatus, SetStockKingBackgroundLearning, GetStockKingAutoRecommendations, SetStockKingAutoRecommendations } from '../../wailsjs/go/main/App'
import { useMessage } from 'naive-ui'
import { toResearchCode } from '../utils/symbol'
import PickIndicatorEvidence from './PickIndicatorEvidence.vue'
import PicksLedger from './PicksLedger.vue'
import { predictionSummary, portfolioSummary, nextDayPredictionSummary } from '../utils/learningStatus.mjs'
import { entryExecutionSummary, primaryReadinessSummary } from '../utils/recommendationQuality.mjs'
import { explainPick, PICK_BRANCHES, isEvidenceRuleVersion } from '../utils/pickExplain.mjs'
import { createPicksRefreshController, readDisplayedPicks, saveDisplayedPicks, selectDisplayedPicks } from '../utils/picksRefresh.mjs'
import { withRecordReadTimeout } from '../utils/recordRead.mjs'
import { nextDayQueueLabel, nextDayTouchLabel, savedRecommendationSummary, primaryRecommendationPicks, primaryRecommendationState, primaryAdmissionReasons, marketBreadthSummary, firstRecommendationEvidence, isDailyPrimaryRun, dailyObservationPicks, formatStrategyEvidence, channelAssessment, channelWindowNote } from '../utils/pickLedger.mjs'
import { premarketDisplayState, premarketText, premarketQuoteState, premarketPlanLabel } from '../utils/premarket.mjs'
import { opportunityDisplay, opportunityRecommendations } from '../utils/opportunityDisplay.mjs'
import { themeBoardDisplay, themeFeedbackDisplay, marketBriefDisplay, themePercent } from '../utils/themeDisplay.mjs'
import { runCustomStockScreen } from '../utils/customStockScreen.mjs'
import { StartKingPicksStrategyRefresh, GetKingPicksStrategies, ImportKingPicksStrategy, PreviewKingPicksStrategy, SetKingPicksStrategyEnabled } from '../../wailsjs/go/main/App'
import { readStrategyChoices, readPinnedStrategy, savePinnedStrategy, cacheStrategyChoices, validateStrategyCatalog } from '../utils/picksStrategyCatalog.mjs'

const router = useRouter()
const message = useMessage()
const darkTheme = inject('appDarkTheme', ref(true))
const loading = ref(false), refreshError = ref(''), viewingHistory = ref(false), methodVisible = ref(false), selectedPick = ref(null), explanationVisible = ref(false)
const restoring = ref(true), restoreError = ref('')
const displayRecovery = ref(null)
const refreshProgress = ref(0), refreshStage = ref(''), refreshElapsed = ref(0)
const refreshNotice = ref('')
const runningStrategy = ref('')
const isV11 = computed(() => isEvidenceRuleVersion(adaptive.value.scoreVersion || adaptive.value.modelVersion) || adaptivePicks.value.some(pick => isV11Pick(pick)))
const explanation = computed(() => explainPick(selectedPick.value || {}))
const selectedEvidenceSummary = computed(() => selectedPick.value?.displayEvidenceMode === 'summary')
function showWhy(pick, insufficient = false) { selectedPick.value = pick; selectedIsInsufficient.value = insufficient; explanationVisible.value = true }
const engine = ref({ state: 'starting', ready: false })
const maxPerBoard = ref(5)
let snapshotStorage = null
try { snapshotStorage = window.localStorage } catch (_) { /* Local preferences may be unavailable. */ }
const pinnedStrategy = ref(readPinnedStrategy(snapshotStorage))
const selectedStrategy = ref(pinnedStrategy.value || 'all')
const strategies = ref(readStrategyChoices(snapshotStorage)), strategyCatalogError = ref(''), availableRuleFields = ref([])
const catalogVerified = ref(false), checkingStrategy = ref(false), pinError = ref('')
let catalogRequest = null, catalogGeneration = 0
const strategyFingerprints = ref({})
const ruleDraft = ref(''), ruleBusy = ref(''), ruleError = ref(''), importedRule = ref(null), rulePreview = ref(null)
const enabledStrategies = computed(() => strategies.value.filter(item => item.enabled && item.id !== 'all'))
const pinChoice = computed(() => strategies.value.find(item => item.id === pinnedStrategy.value))
const pinUnavailable = computed(() => !!pinnedStrategy.value && catalogVerified.value && !pinChoice.value?.enabled)
const otherChoices = computed(() => enabledStrategies.value.filter(item => item.id !== pinnedStrategy.value))
const customStrategies = computed(() => strategies.value.filter(item => !item.builtin && item.id !== 'all'))
const ruleExample = JSON.stringify({id:'custom.trend_example',name:'我的趋势策略',version:'1',baseStrategy:'trend_space',conditions:[{field:'rewardRisk',op:'gte',value:1.5}],exclusions:[],rankBy:{field:'rewardRisk',direction:'desc'}}, null, 2)
watch(ruleDraft, () => { importedRule.value = null; rulePreview.value = null; ruleError.value = '' })
function loadStrategies({ invalidate = false } = {}) {
  if (typeof GetKingPicksStrategies !== 'function') return Promise.resolve(false)
  if (catalogRequest && !invalidate) return catalogRequest
  const generation = ++catalogGeneration
  catalogRequest = (async () => {
    try {
      const response = await withRecordReadTimeout(Promise.resolve().then(() => GetKingPicksStrategies()), 20000)
      if (disposed || generation !== catalogGeneration) return false
      const catalog = validateStrategyCatalog(response)
      strategies.value = catalog.items
      strategyFingerprints.value = {...(catalog.strategyFingerprints || {}), ...(catalog.defaultStrategyFingerprint ? {all:catalog.defaultStrategyFingerprint} : {})}
      availableRuleFields.value = Array.isArray(catalog.availableFields) ? catalog.availableFields : Object.entries(catalog.availableFields || {}).map(([field,name]) => ({field,name}))
      cacheStrategyChoices(snapshotStorage, catalog.items)
      catalogVerified.value = true
      if (selectedStrategy.value !== 'all' && selectedStrategy.value !== pinnedStrategy.value &&
          !enabledStrategies.value.some(item => item.id === selectedStrategy.value)) {
        selectedStrategy.value = pinnedStrategy.value || 'all'
      }
      strategyCatalogError.value = ''
      return true
    } catch (error) {
      if (!disposed && generation === catalogGeneration) strategyCatalogError.value = error?.message || String(error)
      return false
    } finally {
      if (generation === catalogGeneration) catalogRequest = null
    }
  })()
  return catalogRequest
}
function toggleStrategyPin() {
  const choice = selectedStrategy.value
  if (!choice || choice === 'all') return
  const next = choice === pinnedStrategy.value ? '' : choice
  try {
    savePinnedStrategy(snapshotStorage, next)
    const wasUnavailable = pinUnavailable.value
    pinnedStrategy.value = next
    if (!next && wasUnavailable) selectedStrategy.value = 'all'
    pinError.value = ''
  } catch (_) {
    pinError.value = '无法保存置顶设置，请检查本机存储后重试。'
  }
}
async function readRuleFile(event) {
  const file = event.target?.files?.[0]
  if (!file || ruleBusy.value) return
  try {
    if (file.size > 65536) throw new Error('算法 JSON 文件不能超过 64 KB。')
    ruleDraft.value = await file.text()
  } catch (error) { ruleError.value = error?.message || String(error) }
  finally { if (event.target) event.target.value = '' }
}
async function importRule() {
  if (ruleBusy.value) return
  ruleBusy.value = 'import'; ruleError.value = ''; importedRule.value = null; rulePreview.value = null
  try {
    const definition = JSON.parse(ruleDraft.value)
    if (!definition || typeof definition !== 'object' || Array.isArray(definition)) throw new Error('请输入一个算法 JSON 对象。')
    const response = await ImportKingPicksStrategy(definition)
    if (disposed) return
    importedRule.value = response.strategy
    await loadStrategies({ invalidate: true })
  } catch (error) { if (!disposed) ruleError.value = error?.message || String(error) }
  finally { ruleBusy.value = '' }
}
function chooseImportedRule(rule) { importedRule.value = rule; rulePreview.value = null; ruleError.value = '' }
async function previewRule() {
  if (!importedRule.value || ruleBusy.value) return
  const runId = publication.value?.runId
  if (!runId) { ruleError.value = '请先读取一轮已保存推荐，作为试跑的数据来源。'; return }
  ruleBusy.value = 'preview'; ruleError.value = ''; rulePreview.value = null
  try {
    const preview = await withRecordReadTimeout(PreviewKingPicksStrategy(importedRule.value.id, runId), 50000)
    if (!disposed) rulePreview.value = preview
  } catch (error) { if (!disposed) ruleError.value = error?.message || String(error) }
  finally { ruleBusy.value = '' }
}
async function enableRule() {
  if (ruleBusy.value || rulePreview.value?.status !== 'previewed' || !importedRule.value) return
  ruleBusy.value = 'enable'; ruleError.value = ''
  try {
    const receipt = rulePreview.value.previewReceipt || {}
    const response = await SetKingPicksStrategyEnabled(importedRule.value.id, true, receipt.ruleVersion || importedRule.value.version, receipt.ruleFingerprint || receipt.fingerprint || '')
    if (disposed) return
    importedRule.value = response.strategy
    rulePreview.value = null
    await loadStrategies({ invalidate: true })
    message.success('算法已启用，可在下次刷新时选择；定时扫描将纳入该算法。')
  } catch (error) { if (!disposed) ruleError.value = error?.message || String(error) }
  finally { ruleBusy.value = '' }
}
async function disableRule(rule) {
  if (ruleBusy.value || loading.value || rule.builtin || !rule.enabled) return
  ruleBusy.value = 'disable'; ruleError.value = ''
  try {
    const response = await SetKingPicksStrategyEnabled(rule.id, false, rule.version, rule.ruleFingerprint || '')
    if (disposed) return
    if (importedRule.value?.id === rule.id) { importedRule.value = response.strategy; rulePreview.value = null }
    await loadStrategies({ invalidate: true })
    message.success('算法已停用，后续扫描不再使用；历史推荐保持原样。')
  } catch (error) { if (!disposed) ruleError.value = error?.message || String(error) }
  finally { ruleBusy.value = '' }
}
const result = ref({ tiers: {}, kechuang: [], nonKeChuang: [], generatedAt: '', diagnostics: {} })
const displayedResult = ref(null)
const classicResult = ref({ tiers: {}, kechuang: [], nonKeChuang: [], generatedAt: '', diagnostics: {} })
const activeTier = ref('regular')
const precisionProfile = ref('regular')
const activeBoard = ref('nonKeChuang')
const viewMode = ref('adaptive')
const moreDetailsOpen = ref(false)
const pageActive = ref(true)
const ledgerModes = ['records', 'reviews', 'learning']
const visitedLedgerModes = ref([])
const recordsRefreshToken = ref(0)
const recordsView = ref('current')
const reviewFilter = ref(null)
let snapshotRequest = 0
watch(viewMode, mode => {
  if (ledgerModes.includes(mode) && !visitedLedgerModes.value.includes(mode)) visitedLedgerModes.value.push(mode)
})
watch(() => router.currentRoute?.value, route => {
  if (route?.name === 'kingPicks' && route.query?.view === 'records') openRecommendationRecords()
}, { immediate: true })
const backgroundEnabled = ref(true)
const recommendationsEnabled = ref(true)
const backgroundStatus = ref({ status: 'never_run', updatedAt: '' })
const historyVisible = ref(false)
const historyLoading = ref(false)
const historyItems = ref([])
let disposed = false, savedSyncTimer = null, savedSyncInFlight = false, displayReadPromise = null, displayRevision = 0, startupPolls = 0
const pageResult = computed(() => viewMode.value === 'classic' ? classicResult.value : result.value)
const refreshController = createPicksRefreshController({
  startTask: (max, strategyId) => {
    if (typeof StartKingPicksStrategyRefresh === 'function') return StartKingPicksStrategyRefresh(max, strategyId)
    if (strategyId === 'all') return StartKingPicksRefresh(max)
    throw new Error('当前引擎无法按指定打法刷新，请重新打开软件后重试。')
  },
  getTask: GetKingPicksRefreshTask,
  getDisplay: GetDisplayedKingPicks,
  getSnapshot: GetKingPicksSnapshot,
  storage: snapshotStorage,
  onState(state) {
    loading.value = state.loading
    refreshProgress.value = state.progress
    refreshStage.value = state.message
    refreshElapsed.value = state.elapsedSeconds
    refreshError.value = state.error
    refreshNotice.value = state.notice || ''
    runningStrategy.value = state.strategyName || strategies.value.find(item => item.id === state.strategyId)?.name || (state.strategyId === 'all' ? '全部打法' : state.strategyId || '')
  },
  onResult(fresh) {
    displayRecovery.value = fresh?.displayRecovery || null
    displayRevision++
    const saved = selectDisplayedPicks(displayedResult.value, fresh)
    displayedResult.value = saved
    const freshId = fresh.displayRunId || fresh.adaptive?.run_id || fresh.adaptive?.runId
    const savedId = saved?.displayRunId || saved?.adaptive?.run_id || saved?.adaptive?.runId
    const completedEarlierRun = Boolean(freshId && savedId && freshId !== savedId)
    result.value = completedEarlierRun ? fresh : saved
    restoring.value = false
    restoreError.value = ''
    viewingHistory.value = completedEarlierRun
    saveDisplayedPicks(snapshotStorage, saved)
    if (fresh.recommendationSyncError) message.warning(`精选已生成，但推荐记录同步失败：${fresh.recommendationSyncError}`)
  },
})

const tierOptions = [
  { key: 'conservative', label: '保守', note: '低波稳健' },
  { key: 'regular', label: '均衡', note: '均衡多因子' },
  { key: 'aggressive', label: '进攻', note: '1–3 日潜力' },
]

const tierData = computed(() => {
  const data = classicResult.value?.tiers?.[activeTier.value]
  if (data) return data
  if (activeTier.value === 'regular') {
    return { kechuang: classicResult.value?.kechuang || [], nonKeChuang: classicResult.value?.nonKeChuang || classicResult.value?.non_kechuang || [] }
  }
  return { kechuang: [], nonKeChuang: [] }
})
const picks = computed(() => tierData.value?.[activeBoard.value] || [])
const shortfall = computed(() => Number(tierData.value?.shortfall?.[activeBoard.value] || 0))
const adaptive = computed(() => result.value?.adaptive || { candidates: [], changes: {}, calibration: {} })
const recordsRunId = computed(() => adaptive.value.run_id || adaptive.value.runId || result.value.displayRunId || '')
const premarketNow = ref(Date.now())
let premarketTimer = null
const opportunities = computed(() => opportunityDisplay(adaptive.value.opportunityChannels, premarketNow.value, viewingHistory.value,
  adaptive.value.dataQuality || adaptive.value.data_quality || {}))
const themeBoard = computed(() => themeBoardDisplay(adaptive.value.themeBoard || pageResult.value.themeBoard, premarketNow.value, viewingHistory.value))
const themeFeedback = computed(() => themeFeedbackDisplay(
  (!viewingHistory.value && pageResult.value.currentThemeFeedback) || adaptive.value.themeFeedback || pageResult.value.themeFeedback,
  premarketNow.value, viewingHistory.value))
const marketBrief = computed(() => marketBriefDisplay(adaptive.value.marketBrief || pageResult.value.marketBrief,
  premarketNow.value, viewingHistory.value, opportunities.value.cards, adaptivePicks.value))
const publication = computed(() => {
  const saved = adaptive.value.publishedPicks
  return saved?.status === 'published' && saved.runId && saved.runId === recordsRunId.value && Array.isArray(saved.items) ? saved : null
})
const rankedPicks = computed(() => publication.value?.items || [])
const heatWatch = computed(() => publication.value?.heatWatch || [])
const heatWatchExpanded = ref(false)
const visibleHeatWatch = computed(() => heatWatchExpanded.value ? heatWatch.value : heatWatch.value.slice(0, 10))
watch(() => publication.value?.runId, () => { heatWatchExpanded.value = false })
const displayedChannels = computed(() => (publication.value?.channels || []).map(channel => ({
  ...channel,
  publishedCount: rankedPicks.value.filter(stock => stock.strategyMatches?.some(match =>
    match.id === channel.id && match.version === channel.version)).length,
})))
const screenVisible = ref(false), screenDraft = ref(''), screenQuery = ref(''), screenPage = ref(0)
function openCustomScreen() {
  void loadStrategies()
  try { screenQuery.value = snapshotStorage?.getItem('stock-king.custom-screen.v1') || '' } catch (_) { /* Storage is optional. */ }
  screenDraft.value = screenQuery.value
  screenPage.value = 0
  screenVisible.value = true
}
const screenResult = computed(() => runCustomStockScreen(screenQuery.value, adaptive.value.customScreen?.rows || []))
const screenMatches = computed(() => screenResult.value.matches.slice(screenPage.value * 5, (screenPage.value + 1) * 5))
watch(() => adaptive.value.generatedAt || result.value.generatedAt, () => { screenPage.value = 0 })
function applyCustomScreen() {
  screenPage.value = 0
  screenQuery.value = screenDraft.value.trim()
  if (screenResult.value.status === 'invalid') return
  try { snapshotStorage?.setItem('stock-king.custom-screen.v1', screenQuery.value) } catch (_) { /* Results remain available. */ }
}
const activeFeedback = computed(() => themeFeedback.value.marketBriefFeedback || themeFeedback.value)
const feedbackHeading = computed(() => {
  if (viewingHistory.value) return '历史反馈 · 当时已知结果'
  const today = new Date(premarketNow.value).toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' })
  return (themeFeedback.value.marketBriefFeedback?.sourceDay || themeFeedback.value.sourceDay) === today ? '今日反馈 · 盘后复盘' : '昨日反馈'
})
const showAllOpportunityObservations = ref(false)
const visibleOpportunityObservations = computed(() => showAllOpportunityObservations.value
  ? opportunities.value.observations : opportunities.value.observations.slice(0, 10))
function toggleOpportunityObservations() { showAllOpportunityObservations.value = !showAllOpportunityObservations.value }
watch(() => adaptive.value.run_id || adaptive.value.runId || adaptive.value.generatedAt || result.value.generatedAt,
  () => { showAllOpportunityObservations.value = false })
const premarketAssessment = computed(() => adaptive.value.premarketAssessment)
const premarketView = computed(() => premarketDisplayState(premarketAssessment.value, premarketNow.value, viewingHistory.value))
const premarketPicks = computed(() => Array.isArray(adaptive.value.premarketCandidates) ? adaptive.value.premarketCandidates : [])
const premarketCards = computed(() => premarketPicks.value.map(pick => ({ pick,
  quoteState: premarketQuoteState(pick, premarketView.value, premarketNow.value),
  planLabel: premarketPlanLabel(pick, premarketView.value),
})))
const currentPremarketQuoteCount = computed(() => premarketCards.value.filter(card => card.quoteState.current).length)
const premarketExclusions = computed(() => {
  const labels = { daily_missing_stale_or_invalid: '日线基准缺失、过期或无效', previous_session_trend_not_confirmed: '昨夜趋势条件未满足',
    known_negative_earnings: '已知负面业绩风险', known_large_unlock: '已知大额解禁风险', unsupported_or_risk_board: '板块或名称风险筛除',
    suspended_locked_or_special_session: '停牌、封板或特殊交易状态', daily_quote_price_basis_mismatch: '昨收与报价口径不一致',
    daily_support_invalidated: '支撑结构失效', limit_up_without_buyable_trade_evidence: '封板且缺少可买成交证据' }
  return Object.entries(premarketAssessment.value?.excludedCounts || {}).filter(([, count]) => Number(count) > 0)
    .map(([key, count]) => `${labels[key] || '其他未通过条件'} ${count} 只`).join('；')
})
function updatePremarketClock() {
  if (premarketTimer !== null) clearTimeout(premarketTimer)
  premarketTimer = null
  premarketNow.value = Date.now()
  if (!disposed && pageActive.value && (premarketView.value.current || themeBoard.value.fresh || marketBrief.value.currentQuotes || opportunities.value.cards.some(card => card.current))) premarketTimer = setTimeout(updatePremarketClock, 1000)
}
watch([premarketAssessment, () => adaptive.value.opportunityChannels, () => adaptive.value.themeBoard,
  () => pageResult.value.currentThemeFeedback, () => adaptive.value.marketBrief, () => pageResult.value.marketBrief, viewingHistory], updatePremarketClock)
const snapshotIsOld = computed(() => {
  const raw = adaptive.value.generatedAt || result.value.generatedAt
  const stamp = raw ? new Date(raw) : null
  if (!stamp || Number.isNaN(stamp.getTime())) return false
  const options = { timeZone: 'Asia/Shanghai' }
  return stamp.toLocaleDateString('sv-SE', options) < new Date().toLocaleDateString('sv-SE', options)
})
const adaptivePicks = computed(() => primaryRecommendationPicks(adaptive.value, precisionProfile.value))
const isDailyPrimary = computed(() => isDailyPrimaryRun(adaptive.value))
const hasDailyObservation = computed(() => ['daily_observation', 'mixed_intraday_and_daily_observation'].includes(adaptive.value.primarySelectionMode)
  || dailyObservationPicks(adaptive.value, precisionProfile.value).length > 0)
const dailyPicks = computed(() => isDailyPrimary.value ? adaptivePicks.value : dailyObservationPicks(adaptive.value, precisionProfile.value))
const hasDailyEvidence = computed(() => isDailyPrimary.value || hasDailyObservation.value)
const dailyAssessment = computed(() => adaptive.value.dailyAssessment || {})
const dailyRankMeaning = computed(() => dailyAssessment.value.policyContract?.meaning
  || dailyPicks.value[0]?.rankMeaning || '排序口径以本轮保存的规则版本为准。')
const dailyAttackWatchlist = computed(() => Array.isArray(adaptive.value.dailyAttackWatchlist) ? adaptive.value.dailyAttackWatchlist : [])
const dailyAuditSummary = computed(() => {
  const rows = Array.isArray(adaptive.value.dailyRejectionLedger) ? adaptive.value.dailyRejectionLedger : []
  const labels = { excluded: '基础条件未通过', profile_rejected: '均衡档条件未通过', ranked_out: '均衡档合格但未入前列', qualified_below_top_n: '均衡档合格但未入前列', selected_regular: '已入选均衡档', observed_regular: '均衡档日线观察', observation_below_top_n: '均衡档观察合格但未入前列' }
  const counts = rows.reduce((result, row) => {
    const state = labels[row.state] ? row.state : 'unknown'
    result[state] = (result[state] || 0) + 1
    return result
  }, {})
  return Object.entries(counts).map(([key, count]) => `${labels[key] || '其他已记录状态'} ${count} 只`).join('；')
})
const dailyEmotionPanel = computed(() => adaptive.value.marketEmotionPanel || {})
const dailyEmotionMetrics = computed(() => {
  const features = dailyEmotionPanel.value.features || {}
  return [
    ['advancing_pct', '上涨占比', '%'], ['limit_up_pct', '涨停占比', '%'], ['limit_down_pct', '跌停占比', '%'],
    ['broken_board_pct', '触板后未封住占比', '%'], ['previous_limit_premium_pct', '昨日涨停群体当前平均溢价', '%'],
    ['previous_limit_promotion_pct', '昨日涨停群体晋级率', '%'], ['same_slot_history_sessions', '同刻历史', ' 个交易日'],
  ].map(([key, label, unit]) => {
    const diagnostic = dailyEmotionPanel.value.emotionDiagnostics?.metrics?.[key]
    const value = diagnostic ? diagnostic.value : features[key]
    return { key, label, value: value == null ? '未取得' : `${dailyValue(value)}${unit}`,
      history: diagnostic ? `历史 ${diagnostic.historySampleCount ?? 0}/${diagnostic.requiredHistorySessions ?? 60} 个同刻样本` : '',
      percentile: diagnostic ? diagnostic.empiricalPercentile == null ? '历史分位未取得' : `历史分位 ${dailyValue(diagnostic.empiricalPercentile)}%` : '' }
  })
})
const dailyDisplayMessage = computed(() => precisionProfile.value === 'regular' ? dailyAssessment.value.message
  : `日线条件推荐${adaptivePicks.value.length}只（${{ conservative: '稳健', aggressive: '激进' }[precisionProfile.value] || precisionProfile.value}档）；查看本档价格与风险检查结果。`)
const primaryContractKnown = computed(() => isDailyPrimary.value || hasDailyObservation.value || Boolean(adaptive.value.recommendationPolicy))
const primaryReadiness = computed(() => primaryReadinessSummary(viewingHistory.value ? adaptive.value.primaryReadiness : result.value.currentPrimaryReadiness || adaptive.value.currentPrimaryReadiness || adaptive.value.primaryReadiness, adaptive.value.coldStartResearch))
const primaryPicksTitle = computed(() => isDailyPrimary.value ? `日线条件推荐 · ${adaptivePicks.value.length} 只`
  : primaryReadiness.value?.modelPending && !adaptivePicks.value.length ? '模型验证精选 · 等待模型验证'
  : primaryContractKnown.value ? `模型验证精选 · ${adaptivePicks.value.length} 只通过准入` : `旧版候选 · ${adaptivePicks.value.length} 只`)
const primaryObjective = computed(() => isDailyPrimary.value
  ? '日线评估目标：基于已完成日K、当日报价及披露风险筛选，观察下一交易日（T+1）的价格结构与合法退出条件。'
  : hasDailyObservation.value
  ? '主推荐须通过分钟结构、市场环境、板块联动、资金与风险核验；日线观察独立保留，不计入主推荐。'
  : adaptive.value.primaryObjective === 'morning_signal_to_same_session_close'
  ? '上午评估目标：首次推荐参考价到当日收盘的价格变化，同时评估日内回撤。'
  : adaptive.value.primaryObjective === 'entry_today_exit_next_session'
    ? '评估目标：当日入场后，在下一交易日可合法退出时的表现。'
    : '该快照未记录新的评估目标；保留原版本含义，不能视为当日上涨预测。')
const primaryEmptyMessage = computed(() => isDailyPrimary.value
  ? dailyDisplayMessage.value || (dailyAssessment.value.status === 'outside_continuous_trading_window'
    ? '当前不在日线条件推荐的连续交易核验时段，保留已保存记录。'
    : '本轮没有同时满足日K、报价、已披露风险与本档价格条件的日线候选。')
  : adaptive.value.admissionDiagnostics?.summary || (result.value.generatedAt
  ? primaryContractKnown.value
    ? '主推荐 0 只：本轮没有同时通过数据、板块资金和风险准入的候选。缺数据或条件不满足时保持空榜。'
    : '该旧版快照没有交易候选；研究观察独立保留，不按当前准入重新判定历史。'
  : '尚未保存扫描，请点击“刷新扫描”。盘前当日分钟证据可能尚未形成。'))
const invalidatedPicks = computed(() => {
  const items = [...(adaptive.value.invalidatedCandidates || []), ...(adaptive.value.candidates || [])]
  const seen = new Set()
  return items.filter(pick => {
    const code = codeOf(pick)
    if (!['invalidated', 'withdrawn'].includes(pick.currentSignalState) || seen.has(code)) return false
    seen.add(code)
    return true
  })
})
const nextDayWatchlist = computed(() => Array.isArray(adaptive.value?.nextDayWatchlist) ? adaptive.value.nextDayWatchlist : [])
const firstBoardPicks = computed(() => adaptive.value.nextDayResearch?.retrospectiveProjection ? [] :
  nextDayWatchlist.value.filter(pick => {
    const signal = pick.nextDaySignal || {}
    return signal.queue === 'first_board' && signal.touchedLimitToday === false && signal.selected !== false
      && signal.selectionEligible !== false && signal.sourceUsableAtCompletion !== false && signal.limitEntry?.eligible === true
  }))
const benchmarkStocks = computed(() => marketBrief.value.focusStocks.filter(stock => ['at_limit', 'touched_limit'].includes(stock.limitEntry?.status)))
const unverifiedFocus = computed(() => marketBrief.value.focusStocks.filter(stock => stock.limitEntry?.status === 'unavailable'))
const focusIdeas = computed(() => marketBrief.value.focusStocks.filter(stock => !benchmarkStocks.value.includes(stock) && !unverifiedFocus.value.includes(stock)))
const nextDayContinuationWatchlist = computed(() => Array.isArray(adaptive.value?.nextDayContinuationWatchlist) ? adaptive.value.nextDayContinuationWatchlist : [])
const savedRecommendations = computed(() => savedRecommendationSummary(adaptive.value))
const nextDayQueues = computed(() => [
  ...(nextDayWatchlist.value.length || savedRecommendations.value.splitQueues ? [{ key: savedRecommendations.value.splitQueues ? 'first_board' : 'legacy', picks: nextDayWatchlist.value, title: savedRecommendations.value.splitQueues ? '未触板潜伏 · 研究观察' : '次日观察 · 历史未分队列' }] : []),
  ...(nextDayContinuationWatchlist.value.length ? [{ key: 'continuation', picks: nextDayContinuationWatchlist.value, title: '已触板延续 · 辅助观察' }] : []),
])
const precisionWatchlist = computed(() => (adaptive.value?.precisionWatchlist || []).filter(p => !p.precisionDecision?.profiles?.[precisionProfile.value]?.entryEligible))
const adaptiveCards = computed(() => isDailyPrimary.value ? [] : adaptivePicks.value.map((pick, index) => ({ pick: { ...pick, rank: index + 1 }, detail: explainPick(pick) })))
const dailyExcluded = computed(() => Object.entries(dailyAssessment.value.excludedCounts || {}).map(([key, count]) => ({ key, count, label: dailyReason(key) })))
const insufficientCards = computed(() => (Array.isArray(adaptive.value?.evidenceInsufficient) ? adaptive.value.evidenceInsufficient : []).map(pick => ({ pick, detail: explainPick(pick) })))
const selectedIsInsufficient = ref(false)
const quoteCoverage = computed(() => adaptive.value?.dataQuality?.quote_coverage)
const researchCoverage = computed(() => {
  const quality = adaptive.value?.dataQuality || {}
  return {
    universe: quality.research_universe_count ?? quality.mainboard_count ?? '未知',
    queued: quality.research_count ?? '未知',
    completed: quality.deep_research_count ?? quality.evidence_screen?.researched ?? quality.research_count ?? '未知',
    description: quality.research_coverage || '每轮先做全主板初筛，再对候选进行深度核验；覆盖范围以本轮记录为准。',
  }
})
const quoteCoverageSummary = computed(() => {
  const coverage = quoteCoverage.value
  if (!coverage) return ''
  const providers = Array.isArray(coverage.providers) ? coverage.providers.map(quoteSourceLabel).join(' / ') : ''
  return ['行情核验', providers, `新鲜 ${coverage.fresh ?? '—'}/${coverage.requested ?? '—'} 只`, Number(coverage.missing) > 0 ? `待补 ${coverage.missing} 只` : ''].filter(Boolean).join(' · ')
})
const scheduleSummary = computed(() => {
  const delivery = adaptive.value?.delivery || {}
  if (!delivery.target_at) return ''
  const late = Number(delivery.late_seconds)
  return [`目标 ${sourceClock(delivery.target_at)}`, `实际生成 ${delivery.decision_at ? sourceClock(delivery.decision_at) : '待记录'}`, Number.isFinite(late) && late > 0 ? `晚 ${durationLabel(late)}` : ''].filter(Boolean).join(' · ')
})
const modelMix = computed(() => {
  const counts = {}
  for (const pick of adaptivePicks.value) {
    const branch = pick?.modelBranch || pick?.model || '未知'
    counts[branch] = (counts[branch] || 0) + 1
  }
  return Object.entries(counts).map(([branch, count]) => `${branch}×${count}`).join(' · ') || '暂无候选'
})

function codeOf(pick) { return pick?.symbol?.code || pick?.code || pick?.stock_code || '' }
function nameOf(pick) { return pick?.symbol?.name || pick?.name || pick?.stock_name || codeOf(pick) }
function dailyValue(value, digits = 2) {
  return value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value)) ? Number(value).toFixed(digits) : '未取得'
}
function dailyReason(key) {
  return ({
    unsupported_or_risk_board: '板块或名称风险', daily_history_source_basis_or_latest_session_unverified: '日K来源、价格口径或最近交易日未核验',
    daily_history_prices_invalid: '日K价格或历史长度未通过', quote_or_provider_price_limits_unverified: '报价或涨跌停价未核验',
    daily_quote_previous_close_mismatch: '日K末收盘与报价前收盘不一致', not_tradable_or_limit_locked: '成交状态或涨跌停限制',
    financial_forecast_or_unlock_coverage_missing: '财报、预告或解禁覆盖缺失', financial_context_time_missing_future_or_stale: '财务事件时间未通过',
    financial_report_or_availability_unverified: '财报或披露时间未核验', known_loss_or_nonpositive_earnings: '已知亏损或盈利不足',
    forecast_disclosure_unverified: '业绩预告披露未核验', known_negative_earnings_forecast: '已知负面业绩预告',
    unlock_disclosure_unverified: '解禁披露未核验', unlock_date_unverified: '解禁日期未核验', unlock_ratio_unverified: '解禁比例未核验',
    verified_weak_market: '已核实市场偏弱', daily_uptrend_not_confirmed: '日线趋势条件未满足',
    daily_support_or_upside_space_unknown: '支撑或上方空间未取得', daily_ma5_extension_too_large: 'MA5乖离或ATR距离超出本档条件',
    daily_upside_reward_risk_insufficient: '压力空间与风险距离比不足', known_large_unlock: '已知较大解禁风险',
    known_nonpositive_operating_cash_flow: '经营现金流未达到本档条件',
    current_price_not_above_previous_close: '现价未高于昨收', current_price_not_above_open: '现价未高于开盘',
    current_price_not_above_session_vwap: '现价未高于当日成交均价', intraday_direction_inputs_unverified: '盘中方向数据未核验',
  })[key] || key
}
function dailyIndicators(pick) {
  const labels = { last_close: '上一交易日收盘', ma5: 'MA5', ma10: 'MA10', ma20: 'MA20', high20: '20日高点', high60: '60日高点', low20: '20日低点', atr14: 'ATR14' }
  return (pick.indicatorEvidence || []).map(row => ({ ...row, label: labels[row.key] || row.label || row.key,
    value: row.value == null ? '未取得' : `${dailyValue(row.value)}${row.unit || ''}`, role: '已完成日K证据',
    status: row.status === 'observed' ? '已记录' : '未取得', threshold: '结合当日报价与本档价格条件核验',
    source: row.source || pick.baselineSource || '未记录', asOf: row.asOf || pick.baselineAsOf || '未记录' }))
}
function quoteSourceLabel(source) {
  const label = String(source || '')
  return /tencent/i.test(label) ? '腾讯' : /sina/i.test(label) ? '新浪' : /eastmoney/i.test(label) ? '东方财富' : /tdx/i.test(label) ? '通达信' : label || '来源未知'
}
function sourceTimestamp(value) {
  if (typeof value !== 'string' || !/(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return null
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) ? parsed : null
}
function sourceClock(value) {
  const stamp = sourceTimestamp(value)
  return stamp === null ? '时间未知' : new Date(stamp).toLocaleTimeString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}
function durationLabel(seconds) {
  const rounded = Math.ceil(seconds)
  if (rounded < 60) return `${rounded} 秒`
  if (rounded < 3600) return `${Math.floor(rounded / 60)} 分 ${rounded % 60} 秒`
  return `${Math.floor(rounded / 3600)} 小时 ${Math.floor(rounded % 3600 / 60)} 分`
}
function quoteEvidence(pick) {
  const quote = pick?.quote || {}
  const source = quote.provider_timestamp || quote.source_time
  const sourceAt = sourceTimestamp(source), fetchedAt = sourceTimestamp(quote.fetched_at)
  const delay = sourceAt === null || fetchedAt === null ? '采集延迟未知' : fetchedAt < sourceAt ? '源时间异常' : `采集延迟 ${durationLabel((fetchedAt - sourceAt) / 1000)}`
  return [quoteSourceLabel(quote.source), `源 ${sourceClock(source)}`, delay, quote.public_quote_metadata?.status === 'reference_only' ? '参考报价' : ''].filter(Boolean).join(' · ')
}
function scoreOf(pick) {
  const raw = pick?.finalScore ?? pick?.final_score ?? pick?.nls ?? pick?.tierScore ?? pick?.potentialScore ?? pick?.score
  if (raw === null || raw === undefined || raw === '') return '—'
  const value = Number(raw)
  return Number.isFinite(value) ? value.toFixed(1) : '—'
}
function nextDayScore(pick) {
  const score = pick?.nextDaySignal?.score
  return score != null && Number.isFinite(Number(score)) ? Number(score).toFixed(1) : '—'
}
function nextDayChange(pick) { return pick?.nextDaySignal?.features?.changePct ?? pick?.currentChange }
function percent(value, digits = 2) {
  if (value === null || value === undefined || value === '') return '—'
  const parsed = Number(value)
  return Number.isFinite(parsed) ? `${(parsed * 100).toFixed(digits)}%` : '—'
}
function historicalRateVisible(pick) {
  return pick.probabilityStatus === 'research_rate_available' && pick.similarHistoryFeedback?.status === 'ready' && Number.isFinite(pick.similarHistoryFeedback?.touchWithin3dRate)
}
function modelLabel(pick) { return pick?.modelStatus === 'qualified' ? '正式模型' : '规则观察' }
function reasonsOf(pick) { return pick?.tierReasons || pick?.tier_reasons || [] }
function degradedOf(pick) {
  return [...(pick?.degradedReasons || pick?.degraded_reasons || []), ...(pick?.potentialDegradedReasons || pick?.potential_degraded_reasons || [])]
}
function permissionLabel(pick) {
  const buyability = pick?.buyability || {}
  if (!buyability.permissionRequired) return ''
  const board = String(buyability.permissionBoard || pick?.symbol?.board || '')
  if (board.startsWith('star')) return '需科创板权限'
  if (board.startsWith('chinext')) return '需创业板权限'
  if (board.startsWith('bse')) return '需北交所权限'
  return '需相应交易权限'
}

function internalCode(value) {
  const code = toResearchCode(value)
  if (code.endsWith('.US')) return `gb_${code.slice(0, -3).toLowerCase()}`
  const [symbol, market] = code.split('.')
  return `${market.toLowerCase()}${symbol.toLowerCase()}`
}

async function refresh() {
  if (loading.value || checkingStrategy.value || ruleBusy.value) return
  if (viewMode.value !== 'classic') {
    const requested = selectedStrategy.value
    displayRevision++
    restoring.value = false
    checkingStrategy.value = true
    refreshError.value = ''
    try {
      if (typeof GetKingPicksStrategies === 'function') {
        if (!await loadStrategies()) {
          if (!disposed) refreshError.value = strategyCatalogError.value || '未能核实策略配置，请重试。'
          return
        }
      } else if (requested !== 'all') {
        refreshError.value = '无法核实所选打法，请重新打开软件后重试。'
        return
      }
      if (disposed || loading.value) return
      const choice = strategies.value.find(item => item.id === requested && item.enabled)
      if (requested !== 'all' && !choice) {
        refreshError.value = '所选打法已停用或移除，请重新选择。'
        return
      }
      const fingerprint = strategyFingerprints.value[requested] || choice?.strategyFingerprint || ''
      const accepted = await refreshController.start(maxPerBoard.value, requested, choice?.version || '', fingerprint)
      if (accepted && !disposed && pinnedStrategy.value && selectedStrategy.value === requested) {
        selectedStrategy.value = pinnedStrategy.value
      }
    } finally {
      checkingStrategy.value = false
    }
    return
  }
  loading.value = true; refreshError.value = ''
  refreshStage.value = '正在计算策略分组'; refreshProgress.value = 0; refreshElapsed.value = 0
  try {
    engine.value = await GetEngineStatus()
    if (!engine.value?.ready) throw new Error(engine.value?.message || 'Daily 研究引擎正在启动')
    const fresh = await GetKingPicks(maxPerBoard.value, true)
    if (!disposed) classicResult.value = fresh
  } catch (error) {
    if (!disposed) refreshError.value = error?.message || String(error)
  } finally { if (!disposed) loading.value = false }
}

function mergeAdaptive(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return
  result.value = {
    schemaVersion: 4,
    methodologyVersion: snapshot.modelVersion || snapshot.model_version || 'king-adaptive-skill-v2.3.1',
    generatedAt: snapshot.generatedAt || snapshot.generated_at || '',
    asOfDate: snapshot.asOfDate || snapshot.as_of_date || '',
    adaptive: snapshot,
  }
}

function readSnapshot() {
  const parsed = readDisplayedPicks(snapshotStorage)
  // Cache is a fallback only; first verify the latest completed server scan.
  if (parsed) displayedResult.value = parsed
  return !!parsed
}

function canSyncSavedResults() {
  return !disposed && pageActive.value && document.visibilityState !== 'hidden'
}
function isV11Pick(pick) { return isEvidenceRuleVersion(pick?.scoreVersion) }
function calibrationValue(pick, key) {
  return pick?.probabilityStatus === 'withheld_until_calibrated' || pick?.[key] == null ? '待校准' : percent(pick[key])
}
function factorValue(value) { return value == null || !Number.isFinite(Number(value)) ? '未取得' : Number(value).toFixed(1) }

async function syncSavedResults(refreshDisplay = true) {
  if (disposed || savedSyncInFlight) return
  if (savedSyncTimer !== null) clearTimeout(savedSyncTimer)
  savedSyncTimer = null
  savedSyncInFlight = true
  try {
    if (!canSyncSavedResults()) return
    const status = await GetEngineStatus().catch(() => ({ state: 'unavailable', ready: false }))
    if (disposed) return
    const becameReady = !engine.value?.ready && status?.ready
    engine.value = status
    if (!status?.ready) { startupPolls++; return }
    if (typeof GetKingPicksStrategies === 'function' && (becameReady || !catalogVerified.value || strategyCatalogError.value)) {
      void loadStrategies()
    }
    const waitingForCatalog = typeof GetKingPicksStrategies === 'function' && (!catalogVerified.value || strategyCatalogError.value)
    startupPolls = waitingForCatalog ? startupPolls + 1 : 0
    if (refreshDisplay) await restoreDisplayed()
    if (disposed) return
    const background = await GetStockKingBackgroundStatus().catch(() => null)
    if (background && !disposed) backgroundStatus.value = background
  } finally {
    savedSyncInFlight = false
    if (!disposed && pageActive.value) {
      const needsCatalog = typeof GetKingPicksStrategies === 'function' && (!catalogVerified.value || strategyCatalogError.value)
      const retrySoon = (!engine.value?.ready && startupPolls < 45) || (engine.value?.ready && needsCatalog && startupPolls < 5)
      const delay = document.visibilityState !== 'hidden' && retrySoon ? 2000 : 30000
      savedSyncTimer = setTimeout(syncSavedResults, delay)
    }
  }
}

async function restoreDisplayed() {
  if (disposed) return
  const revision = displayRevision
  try {
    if (!displayReadPromise) {
      const pending = withRecordReadTimeout(GetDisplayedKingPicks(), 50000).finally(() => {
        if (displayReadPromise === pending) displayReadPromise = null
      })
      displayReadPromise = pending
    }
    const payload = await displayReadPromise
    if (disposed || revision !== displayRevision) return
    displayRecovery.value = payload?.displayRecovery || null
    restoreError.value = payload?.displaySyncError || ''
    const saved = selectDisplayedPicks(displayedResult.value, payload)
    if (saved) {
      displayedResult.value = saved
      if (!viewingHistory.value) result.value = saved
      saveDisplayedPicks(snapshotStorage, saved)
    }
    refreshController.resume(payload?.refreshTask)
  } catch (error) {
    if (disposed || revision !== displayRevision) return
    restoreError.value = error?.message || String(error)
    if (!viewingHistory.value && displayedResult.value) result.value = displayedResult.value
  } finally {
    if (!disposed && revision === displayRevision) restoring.value = false
  }
}
function returnToDisplayed() {
  viewingHistory.value = false
  result.value = displayedResult.value || { adaptive: { candidates: [] }, generatedAt: '' }
}
function showCurrentPicks() {
  returnToDisplayed()
  viewMode.value = 'adaptive'
  void restoreDisplayed()
}
function selectView(mode) {
  if (mode === 'adaptive') showCurrentPicks()
}

function historyResult(item) { return item?.result || {} }
function historyCandidates(item) { const run = historyResult(item); return isDailyPrimaryRun(run) ? primaryRecommendationPicks(run) : run?.candidates || [] }
function historyOpportunities(item) { return opportunityRecommendations(historyResult(item).opportunityChannels) }
function historyPremarketCandidates(item) { return historyResult(item)?.premarketCandidates || [] }
function historyNextDayCandidates(item) { return historyResult(item)?.nextDayWatchlist || [] }
function historyContinuationCandidates(item) { return historyResult(item)?.nextDayContinuationWatchlist || [] }
function historySavedSummary(item) { return savedRecommendationSummary(historyResult(item)) }
function hasNextDayHistory(item) { return Array.isArray(historyResult(item)?.nextDayWatchlist) }
function isScanHistory(item) { return ['king_live', 'king_0920', 'king_0922', 'king_0925', 'king_0940', 'king_0955', 'king_1030', 'king_1455'].includes(item?.mode) }
function isReviewHistory(item) { return ['king_review', 'king_weekly'].includes(item?.mode) }
function isRestorableSnapshot(snapshot) {
  const status = String(snapshot?.status || '')
  return Array.isArray(snapshot?.candidates) && !['unavailable', 'failed', 'expired', 'cancelled', 'retired_slot', 'missed_slot', 'not_due', 'already_claimed'].includes(status) && !status.startsWith('skipped')
}
function historySlotLabel(item) {
  if (item?.mode === 'king_review') return '收盘复盘'
  if (item?.mode === 'king_weekly') return '学习检查'
  if (item?.mode === 'king_0925') return '09:25 集合竞价'
  return historyResult(item).scanSlot || String(item?.mode || '').replace('king_', '')
}
function historyStatusLabel(item) {
  const status = historyResult(item).status || item?.status || ''
  if (historyOpportunities(item).length && isRestorableSnapshot(historyResult(item))) return '机会研究已保存'
  if (historyResult(item).premarketAssessment && isRestorableSnapshot(historyResult(item))) return '条件预案已保存'
  return { unavailable: '扫描未完成', failed: '扫描失败', expired: '时段已过期', missed_slot: '已记录遗漏', not_due: '未到执行时点', already_claimed: '本轮已领取', cancelled: '已取消', retired_slot: '旧时点已停用', skipped_non_trading_day: '非交易日已跳过', completed_observations: '观察结果', no_candidates_with_coverage_limits: '未形成候选', audit_only: '已记录' }[status] || (String(status).startsWith('skipped') ? '已跳过' : status)
}
function historyEmptyLabel(item) {
  return historyResult(item).message || (!isRestorableSnapshot(historyResult(item)) ? historyStatusLabel(item) : '本轮无候选 · 请查看覆盖')
}
function reviewSummary(item) {
  const snapshot = historyResult(item)
  return snapshot.observationReview?.summary || snapshot.localTraining?.message || snapshot.message || (item?.mode === 'king_weekly' ? '查看本轮学习记录；训练状态不代表收益表现。' : '本轮保存历史与数据核验记录，未验证成交收益。')
}
function observationChange(value) {
  if (value === null || value === undefined || value === '') return '—'
  const parsed = Number(value)
  return Number.isFinite(parsed) ? `${parsed > 0 ? '+' : ''}${parsed.toFixed(2)}%` : '—'
}
function observationPrice(value) {
  const parsed = Number(value)
  return Number.isFinite(parsed) && parsed > 0 ? parsed.toFixed(2) : '—'
}
function formatTime(value) {
  if (!value) return '时间未知'
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}

async function openHistory() {
  historyVisible.value = true
  historyLoading.value = true
  try {
    const payload = await GetKingPicksHistory(30)
    historyItems.value = (payload?.items || []).filter(item => isScanHistory(item) || isReviewHistory(item))
  } catch (error) {
    message.error(error?.message || String(error))
  } finally { historyLoading.value = false }
}

async function openRecordSnapshot(id) {
  const request = ++snapshotRequest
  try {
    const item = await withRecordReadTimeout(GetKingPicksSnapshot(id))
    if (disposed || request !== snapshotRequest || viewMode.value !== 'records') return
    if (item?.run_id !== id || !isScanHistory(item) || !isRestorableSnapshot(historyResult(item))) throw new Error('原始扫描快照不可用')
    restoreHistory(item)
    moreDetailsOpen.value = true
  } catch (error) {
    if (!disposed && request === snapshotRequest) message.error(error?.message || String(error))
  }
}
function openStockReview(signal) {
  reviewFilter.value = { date: signal.date, symbol: signal.code }
  viewMode.value = 'reviews'
}

function restoreHistory(item) {
  if (!isScanHistory(item)) return
  const snapshot = historyResult(item)
  if (!snapshot || !Array.isArray(snapshot.candidates)) return
  mergeAdaptive({ ...snapshot, run_id: snapshot.run_id || snapshot.runId || item.run_id })
  viewingHistory.value = true
  viewMode.value = 'adaptive'
  historyVisible.value = false
  message.success(`已恢复 ${formatTime(snapshot.generatedAt || item?.as_of)} 的推荐快照`)
}

async function addWatch(pick) {
  const reply = await Follow(internalCode(codeOf(pick)))
  if (reply === '关注成功' || reply === '已经关注了') message.success('已加入自选')
  else message.error(reply)
}

function openKline(pick) {
  router.push({ name: 'klineAnalysis', query: { code: codeOf(pick), name: nameOf(pick) } })
}
function openRecommendationRecords() {
  // Explicitly return to the same persisted scan currently shown in picks.
  recordsView.value = 'current'
  recordsRefreshToken.value++
  viewMode.value = 'records'
}
function openRecommendationHistory() {
  recordsView.value = 'history'
  recordsRefreshToken.value++
  viewMode.value = 'records'
}

async function toggleBackground(value) {
  try {
    await SetStockKingBackgroundLearning(value)
    backgroundEnabled.value = value
    backgroundStatus.value = await GetStockKingBackgroundStatus()
    message.success(value ? '自动学习已开启' : '自动学习已暂停')
  } catch (error) {
    backgroundEnabled.value = !value
    message.error(error?.message || String(error))
  }
}

async function toggleRecommendations(value) {
  try {
    await SetStockKingAutoRecommendations(value)
    recommendationsEnabled.value = value
    backgroundStatus.value = await GetStockKingBackgroundStatus()
    message.success(value ? '自动推荐已开启' : '自动推荐已暂停')
  } catch (error) { message.error(error?.message || String(error)) }
}

onBeforeMount(async () => {
  readSnapshot()
  void syncSavedResults(false)
  const preferences = Promise.allSettled([
    GetStockKingBackgroundLearning().then(value => { if (!disposed) backgroundEnabled.value = value }),
    GetStockKingAutoRecommendations().then(value => { if (!disposed) recommendationsEnabled.value = value }),
  ])
  await restoreDisplayed()
  if (disposed || !pageActive.value) return
  refreshController.resume()
  await preferences
})
onBeforeUnmount(() => {
  disposed = true
  refreshController.dispose()
  if (premarketTimer !== null) clearTimeout(premarketTimer)
  if (savedSyncTimer !== null) clearTimeout(savedSyncTimer)
})
onActivated(() => {
  const returning = !pageActive.value
  pageActive.value = true
  if (returning) void loadStrategies({ invalidate: true })
  updatePremarketClock()
  if (!restoring.value && savedSyncTimer === null) {
    restoring.value = true
    void restoreDisplayed().then(() => {
      if (!disposed && pageActive.value) void syncSavedResults(false)
    })
  }
})
onDeactivated(() => {
  pageActive.value = false
  if (premarketTimer !== null) clearTimeout(premarketTimer)
  premarketTimer = null
  // A reply captured before leaving cannot verify the latest scan on return.
  displayRevision++
  displayReadPromise = null
  restoring.value = false
  methodVisible.value = false
  historyVisible.value = false
  explanationVisible.value = false
  if (savedSyncTimer !== null) clearTimeout(savedSyncTimer)
  savedSyncTimer = null
})
</script>

<template>
  <main class="picks-page" :class="{ dark: darkTheme }">
    <header>
      <h2>{{ viewMode === 'records' ? '推荐记录' : viewMode === 'reviews' ? '延后复盘' : viewMode === 'archive' ? '扫描研究档案' : '精选' }}</h2>
      <n-button v-if="viewMode === 'adaptive' && !viewingHistory" secondary @click="openCustomScreen">自定义选股</n-button>
      <n-button v-if="viewMode === 'adaptive'" secondary @click="openRecommendationRecords">本轮记录</n-button>
      <n-button v-if="viewMode === 'adaptive' && !viewingHistory" secondary @click="reviewFilter=null; viewMode='reviews'">核验结果</n-button>
      <n-button v-if="viewMode !== 'adaptive'" secondary @click="showCurrentPicks">返回精选</n-button>
      <label v-if="viewMode !== 'classic'" class="strategy-picker">下次刷新策略
        <select v-model="selectedStrategy" :disabled="!!ruleBusy" aria-label="下次刷新策略">
          <option v-if="pinnedStrategy" :value="pinnedStrategy">置顶 · {{ pinChoice?.name || pinnedStrategy }}{{ pinUnavailable ? '（不可用）' : '' }}</option>
          <option value="all">全部打法 · 合计最多五只</option>
          <option v-for="strategy in otherChoices" :key="strategy.id" :value="strategy.id">{{ strategy.name }}{{ strategy.version ? ' · v' + strategy.version : '' }}</option>
        </select>
      </label>
      <n-button v-if="viewMode !== 'classic' && selectedStrategy !== 'all'" size="small" :disabled="!!ruleBusy" @click="toggleStrategyPin">{{ selectedStrategy === pinnedStrategy ? '取消置顶' : '置顶此打法' }}</n-button>
      <n-button type="primary" :loading="loading || checkingStrategy" :disabled="!!ruleBusy" title="重新获取行情并在本地计算，成功保存后显示" @click="refresh">刷新扫描</n-button>
    </header>
    <n-alert v-if="strategyCatalogError" type="warning" :show-icon="false">策略列表读取失败：{{ strategyCatalogError }}<n-button text size="small" @click="loadStrategies">重试</n-button></n-alert>
    <n-alert v-if="pinError" type="warning" :show-icon="false">{{ pinError }}</n-alert>
    <n-alert v-if="refreshError" type="warning" :show-icon="false" class="sync-alert">更新未完成：{{ refreshError }}</n-alert>
    <n-alert v-if="refreshNotice" type="info" :show-icon="false" class="sync-alert">{{ refreshNotice }}</n-alert>
    <n-alert v-if="viewingHistory || (!engine.ready && !loading)" type="warning" :show-icon="false" class="sync-alert"><span>{{ viewingHistory ? '正在浏览历史快照' : (engine.message || '引擎正在启动，已保存推荐可以继续查看。') }}</span><n-button v-if="viewingHistory" size="tiny" text @click="returnToDisplayed">返回当前</n-button></n-alert>
    <div v-if="loading" class="refresh-progress" role="status" aria-live="polite"><div><b><template v-if="runningStrategy">{{ runningStrategy }} · </template>{{ refreshStage || '正在扫描' }}</b><span>已用 {{ refreshElapsed }} 秒 · {{ refreshProgress }}%</span></div><n-progress type="line" :percentage="refreshProgress" :show-indicator="false" /><small>完成并保存后更新列表；切换页面后可继续查看进度。</small></div>
    <n-alert v-if="restoreError" type="warning" :show-icon="false" class="sync-alert">最新推荐读取失败：{{ restoreError }}<br/>{{ displayedResult ? '当前显示上次保存的推荐，尚未确认是否最新。' : '暂未取得推荐。' }}<n-button size="tiny" text @click="restoring=true; restoreDisplayed()">重试读取</n-button></n-alert>
    <n-alert v-if="displayRecovery?.status === 'recovering_history' && !viewingHistory" type="info" :show-icon="false" class="sync-alert">{{ displayRecovery.message }} 尚未确认是否为最新结果；还有 {{ displayRecovery.remainingHeaders }} 条历史记录待核对。</n-alert>
    <div v-if="!restoring || viewingHistory" class="picks-meta"><span>{{ pageResult.asOfDate || pageResult.as_of_date || pageResult.generatedAt?.slice(0, 10) || '待生成' }}</span><details class="sk-help-details"><summary>扫描信息</summary><p>生成 {{ pageResult.generatedAt || pageResult.generated_at || '—' }} · 版本 {{ viewMode === 'adaptive' && isDailyPrimary ? dailyAssessment.version || '日线条件规则' : pageResult.methodologyVersion || '兼容旧榜' }}</p><p>后台学习 {{ backgroundEnabled ? '开启' : '暂停' }} · {{ backgroundStatus.status || '未运行' }} {{ backgroundStatus.updatedAt }}</p><p>每轮扫描保留当时证据，可在历史中回看。</p></details></div>
    <section class="picks-controls" aria-label="功能与设置">
      <div class="picks-control-actions">
      <n-button secondary @click="openRecommendationHistory">历史推荐记录</n-button>
      <n-button secondary @click="methodVisible=true">如何使用</n-button>
      <n-input-number v-if="viewMode==='classic'" v-model:value="maxPerBoard" :min="5" :max="50" style="width:112px"><template #suffix>只 / 组</template></n-input-number>
      <div class="background-switch"><n-switch :value="recommendationsEnabled" @update:value="toggleRecommendations" /><span title="北京时间交易日定时扫描；手动刷新不重复计入训练">自动推荐</span></div>
      <div class="background-switch"><n-switch :value="backgroundEnabled" @update:value="toggleBackground" /><span title="控制每周本地训练与模型晋升检查">自动学习</span></div>
      <n-button secondary @click="openHistory">扫描历史</n-button>
      <n-button secondary @click="viewMode='archive'">扫描研究档案</n-button>
      <n-button v-if="viewMode !== 'classic'" secondary @click="restoreDisplayed">读取已保存结果</n-button>
      </div>
    <n-tabs v-model:value="viewMode" @update:value="selectView" type="line" animated class="view-tabs"><n-tab-pane name="adaptive" tab="本地精选" /><n-tab-pane name="records" tab="推荐记录" /><n-tab-pane name="reviews" tab="延后复盘" /><n-tab-pane name="learning" tab="学习状态" /><n-tab-pane name="classic" tab="策略分组" /></n-tabs>
    </section>

    <section v-if="['adaptive','archive'].includes(viewMode) && restoring && !viewingHistory" class="picks-loading" role="status" aria-live="polite"><n-spin size="small" /><span>正在读取最新已完成的推荐…</span></section>
    <section v-if="viewMode === 'adaptive' && (!restoring || viewingHistory)" class="focus-stocks shortlist" aria-label="上涨潜力精选">
      <div class="theme-section-heading"><div><h3>{{ publication?.scanSlot === '0925' ? '09:25 集合竞价精选' : '上涨潜力精选' }}</h3>
        <p v-if="publication">本轮 {{ rankedPicks.length }} 只 · 扫描于 {{ formatTime(publication.asOf) }}<template v-if="publication.publishedAt"> · 发布于 {{ formatTime(publication.publishedAt) }}</template><template v-else-if="publication.recordedAt"> · 补录于 {{ formatTime(publication.recordedAt) }}</template></p><p v-if="publication?.strategyName">本轮打法：{{ publication.strategyName }} · v{{ publication.strategyVersion }}</p></div></div>
      <div v-if="displayedChannels.length" class="strategy-channels" aria-label="本轮各打法结果">
        <article v-for="channel in displayedChannels" :key="channel.id">
          <b>{{ channel.name }} · v{{ channel.version }}</b><span>已推荐 {{ channel.publishedCount }} 只</span>
          <small v-if="!channel.diagnostics && channel.count > channel.publishedCount">本轮规则共命中 {{ channel.count }} 只</small>
          <p v-if="channelAssessment(channel)">{{ channelAssessment(channel) }}</p>
          <p v-if="channelWindowNote(channel, publication, formatTime)">{{ channelWindowNote(channel, publication, formatTime) }}</p>
          <details v-if="Object.keys(channel.exclusions || {}).length"><summary>查看未入选原因</summary>
            <p v-for="(count, reason) in channel.exclusions" :key="reason">{{ reason }} · {{ count }} 只</p>
          </details>
        </article>
      </div>
      <div v-if="rankedPicks.length" class="focus-list">
        <article v-for="stock in rankedPicks" :key="stock.code" class="focus-stock">
          <div class="focus-stock-heading"><div><span class="pick-rank">{{ stock.rank === 1 ? '首选' : '第 ' + stock.rank + ' 名' }}</span><strong>{{ stock.name }}</strong><code>{{ stock.code }}</code></div><n-button size="small" secondary @click="openKline(stock)">查看走势</n-button></div>
          <p v-for="reason in stock.reasons" :key="reason">{{ reason }}</p>
          <details v-if="stock.evidence?.length" class="sk-help-details"><summary>查看入选证据</summary>
            <p v-for="(point, index) in stock.evidence" :key="index" class="theme-source">{{ point.label }} · {{ formatStrategyEvidence(point.value) }}{{ point.unit || '' }} · {{ point.source || '来源未记录' }}<template v-if="point.sourceTime"> · {{ formatTime(point.sourceTime) }}</template></p>
          </details>
          <div v-if="stock.strategyMatches?.length" class="stock-strategies">
            <section v-for="match in stock.strategyMatches" :key="match.id">
              <b>{{ match.name }} · v{{ match.version }}<template v-if="match.rank"> · 该打法第 {{ match.rank }} 名</template></b>
              <p v-for="reason in (match.reasons || []).filter(reason => !stock.reasons?.includes(reason))" :key="reason">{{ reason }}</p>
              <details v-if="match.evidence?.length" class="sk-help-details"><summary>查看打法证据</summary>
                <p v-for="(point, index) in match.evidence" :key="index" class="theme-source">{{ point.label }} · {{ formatStrategyEvidence(point.value) }}{{ point.unit || '' }} · {{ point.source || '来源未记录' }}<template v-if="point.sourceTime"> · {{ formatTime(point.sourceTime) }}</template></p>
              </details>
            </section>
          </div>
          <p v-if="stock.risk">风险：{{ stock.risk }}</p>
          <p class="theme-source">{{ stock.basisLabel || '扫描参考价' }} ¥{{ observationPrice(stock.price) }} · {{ quoteSourceLabel(stock.source) }} · {{ formatTime(stock.sourceTime) }}</p>
        </article>
      </div>
      <p v-else class="shortlist-empty" role="status">{{ publication ? '本轮正式精选为空。' : (adaptive.generatedAt || result.generatedAt) ? '该轮未留存可核验的已发布精选名单。' : '完成扫描后，精选会显示在这里。' }}</p>
      <section v-if="heatWatch.length" aria-label="高热度风向标">
        <div class="theme-section-heading"><div><h3>高热度风向标</h3><p>本轮观察 {{ heatWatch.length }} 只，单独记录热度和入选缺口。</p></div></div>
        <div id="heat-watch-list" class="focus-list"><article v-for="stock in visibleHeatWatch" :key="stock.code" class="focus-stock">
          <div class="focus-stock-heading"><div><strong>{{ stock.name }}</strong><code>{{ stock.code }}</code></div><n-button size="small" secondary @click="openKline(stock)">查看走势</n-button></div>
          <p v-for="reason in stock.reasons" :key="reason">{{ reason }}</p><p v-if="stock.risk">{{ stock.risk }}</p>
          <p class="theme-source">观察参考价 ¥{{ observationPrice(stock.price) }} · {{ quoteSourceLabel(stock.source) }} · {{ formatTime(stock.sourceTime) }}</p>
        </article></div>
        <n-button v-if="heatWatch.length > 10" secondary :aria-expanded="heatWatchExpanded" aria-controls="heat-watch-list" @click="heatWatchExpanded = !heatWatchExpanded">{{ heatWatchExpanded ? '收起风向标' : '查看全部 ' + heatWatch.length + ' 只风向标' }}</n-button>
      </section>
    </section>

    <n-modal v-model:show="screenVisible" preset="card" title="自定义选股" style="width:min(580px, 94vw)" :mask-closable="true">
      <section class="strategy-import" aria-label="导入自定义算法">
        <h3>导入自定义算法</h3><p>导入 JSON 规则，先用已保存行情试跑，再确认启用。试跑结果不写入推荐记录。</p>
        <input type="file" accept="application/json,.json" :disabled="!!ruleBusy" aria-label="选择算法 JSON 文件" @change="readRuleFile" />
        <n-input v-model:value="ruleDraft" type="textarea" :disabled="!!ruleBusy" :autosize="{minRows: 5, maxRows: 14}" :placeholder="ruleExample" :input-props="{ 'aria-label': '算法 JSON' }" />
        <div class="picks-control-actions"><n-button :disabled="!!ruleBusy" @click="ruleDraft=ruleExample">填入示例</n-button><n-button :loading="ruleBusy==='import'" :disabled="!!ruleBusy || !ruleDraft.trim()" @click="importRule">校验并导入</n-button></div>
        <p class="theme-source">baseStrategy 可选已有打法或 eligible（共同准入），conditions 为必须满足的条件，exclusions 为排除项；op 支持 gt（大于）、gte（不小于）、lt（小于）、lte（不大于）、eq（等于）。rankBy.direction 为 asc 或 desc。</p>
        <p v-if="availableRuleFields.length" class="theme-source">可用条件字段：{{ availableRuleFields.map(field => typeof field === 'string' ? field : `${field.field || field.id}（${field.name}）`).join('、') }}</p>
        <div v-if="customStrategies.length" class="custom-rule-list"><p>已导入算法</p><span v-for="rule in customStrategies" :key="rule.id"><n-button size="small" :disabled="!!ruleBusy" @click="chooseImportedRule(rule)">{{ rule.name }} · v{{ rule.version }} · {{ rule.enabled ? '已启用' : '未启用' }}</n-button><n-button v-if="rule.enabled" size="small" :disabled="!!ruleBusy || loading" @click="disableRule(rule)">停用</n-button></span></div>
        <div v-if="importedRule"><p>{{ importedRule.name }} · v{{ importedRule.version }} · {{ importedRule.enabled ? '已启用' : '未启用' }}</p><n-button :loading="ruleBusy==='preview'" :disabled="!!ruleBusy" @click="previewRule">用本轮已保存行情试跑</n-button></div>
        <n-alert v-if="ruleError" type="warning" :show-icon="false">{{ ruleError }}</n-alert>
        <section v-if="rulePreview" class="rule-preview"><b>试跑结果 · {{ rulePreview.items?.length || 0 }} 只</b><p class="theme-source">数据轮次 {{ rulePreview.sourceRunId || rulePreview.runId }} · {{ rulePreview.message || '使用该轮原始证据，不代表当时已经推荐。' }}</p><article v-for="stock in rulePreview.items || []" :key="stock.code"><strong>{{ stock.name }} {{ stock.code }}</strong><p v-for="reason in stock.reasons" :key="reason">{{ reason }}</p></article><p v-if="!rulePreview.items?.length">该轮没有满足规则的股票。</p><n-button type="primary" :disabled="!!ruleBusy || rulePreview.status!=='previewed' || importedRule?.enabled" :loading="ruleBusy==='enable'" @click="enableRule">确认启用此算法</n-button></section>
      </section>
      <form class="custom-screen" @submit.prevent="applyCustomScreen">
        <label for="king-screen-conditions">选股条件</label>
        <n-input v-model:value="screenDraft" type="textarea" :input-props="{ id: 'king-screen-conditions' }" :autosize="{minRows: 2, maxRows: 5}" placeholder="例如：股价低于20元，涨幅大于2%，卖一量不少于1万股" />
        <p class="theme-source">可输入股票名称或代码、题材、股价、涨幅、距涨停幅度、卖一量。多个条件用逗号隔开。</p>
        <n-button type="primary" attr-type="submit">按条件筛选</n-button>
      </form>
      <p class="theme-source" v-if="adaptive.customScreen">扫描 {{ formatTime(adaptive.customScreen.asOf) }} · 本轮研究范围 {{ adaptive.customScreen.checkedCount }} 只，其中 {{ adaptive.customScreen.rows?.length || 0 }} 只尚未触板且有有效卖盘。</p>
      <p v-else class="theme-source">该轮未保存可筛选的板前盘口，请刷新扫描。</p>
      <p v-for="error in screenResult.errors" :key="error" role="alert">{{ error }}</p>
      <div v-if="screenResult.status === 'ready' && adaptive.customScreen" aria-live="polite" class="custom-results">
        <p>{{ screenResult.matches.length ? '匹配 '+screenResult.matches.length+' 只' : '本轮没有股票满足全部条件' }} · {{ screenResult.conditions.join('，') }}</p>
        <article v-for="{row,reasons} in screenMatches" :key="row.code" class="focus-stock">
          <div class="focus-stock-heading"><div><strong>{{ row.name }}</strong><code>{{ row.code }}</code></div><n-button size="small" secondary @click="openKline(row); screenVisible=false">图表</n-button></div>
          <p>{{ reasons.join(' · ') }}</p><small>信号价 ¥{{ observationPrice(row.limitEntry.price) }} · 卖一 ¥{{ observationPrice(row.limitEntry.askPrice) }} · {{ formatTime(row.limitEntry.bookSourceTime) }}</small>
        </article>
        <div v-if="screenResult.matches.length > 5" class="custom-pagination"><n-button :disabled="screenPage===0" size="small" @click="screenPage--">上一页</n-button><span>{{ screenPage+1 }} / {{ Math.ceil(screenResult.matches.length / 5) }}</span><n-button :disabled="(screenPage+1)*5>=screenResult.matches.length" size="small" @click="screenPage++">下一页</n-button></div>
      </div>
    </n-modal>

    <section v-if="(!restoring || viewingHistory) && (viewMode === 'archive' || (viewMode === 'adaptive' && viewingHistory))">
      <section v-if="marketBrief.mainlines.length" class="theme-board market-mainlines" aria-label="题材主线">
        <div class="theme-section-heading"><div><h3>{{ viewingHistory ? '历史主线 · 当时判断' : '今日主线' }}</h3><p>从市场热点出发，跟踪题材与关联股票。</p></div><n-tag size="small" :bordered="false">{{ viewingHistory ? '历史事件快照' : '市场热点跟踪' }}</n-tag></div>
        <p v-if="marketBrief.summary" class="theme-source">{{ marketBrief.summary }}</p>
        <div class="theme-grid">
          <article v-for="theme in marketBrief.mainlines" :key="theme.id" class="theme-card">
            <div class="theme-card-heading"><strong>#{{ theme.rank ?? '—' }} {{ theme.name }}</strong><n-tag size="small" type="info" :bordered="false">{{ theme.statusLabel }}</n-tag></div>
            <p class="mainline-catalyst">{{ theme.catalyst || '该条事件未保存催化说明' }}</p>
            <p class="theme-source">事件 {{ theme.eventDate || formatTime(theme.eventSourceTime) }} · {{ theme.source || '来源未记录' }}</p>
            <details class="sk-help-details"><summary>关联股票与市场证据</summary>
              <p>关联报价核验 {{ theme.quoteCoverage.validCount ?? '未知' }} / {{ theme.quoteCoverage.expectedCount ?? '未知' }} 只；{{ theme.rankScope }}</p>
              <p>事件源时间 {{ formatTime(theme.eventSourceTime) }}</p>
              <p v-if="theme.leaders?.length">关联股票 {{ theme.leaders.join('、') }}</p>
              <p v-if="theme.heat != null">事件热度 {{ theme.heat }}，不是上涨概率。</p>
              <p v-if="theme.funds?.netInflow != null">概念资金快照净额 {{ dailyValue(theme.funds.netInflow / 10000) }} 万元 · 采集 {{ formatTime(theme.funds.snapshotObservedAt) }}<template v-if="!theme.funds.sourceTime">；未取得行情源时间，仅作背景参考</template></p>
              <p v-for="(news, index) in theme.news" :key="index">{{ news.title }} · {{ formatTime(news.sourceTime) }}</p>
            </details>
          </article>
        </div>
      </section>
      <section v-else class="theme-board" aria-label="题材主线">
        <div class="theme-section-heading"><div><h3>{{ themeBoard.title }}</h3><p>先确认热门题材，再比较核心股票与入场位置。</p></div><n-tag size="small" :type="themeBoard.fresh ? 'info' : 'warning'" :bordered="false">{{ themeBoard.stateLabel }}</n-tag></div>
        <p class="theme-source">来源 {{ themeBoard.source || '未记录' }} · 行情源时间 {{ formatTime(themeBoard.sourceTime) }}</p>
        <div v-if="themeBoard.themes.length" class="theme-grid">
          <article v-for="theme in themeBoard.cards" :key="theme.id" class="theme-card" :class="{ 'theme-selected': theme.selected }">
            <div class="theme-card-heading"><strong>#{{ theme.rank ?? '—' }} {{ theme.name }}</strong><n-tag size="small" :type="theme.selected ? 'info' : 'default'" :bordered="false">{{ theme.selected ? '本轮主线' : '观察' }} · {{ theme.stage }}</n-tag></div>
            <p>当日 {{ themePercent(theme.changePct, 2, true) }} · 上涨家数 {{ themePercent(theme.breadthPct, 1) }} · {{ theme.stage }}</p>
            <details class="sk-help-details"><summary>题材强度与完整证据</summary>
            <dl class="theme-metrics"><div><dt>当日涨跌</dt><dd>{{ themePercent(theme.changePct, 2, true) }}</dd></div><div><dt>上涨家数占比</dt><dd>{{ themePercent(theme.breadthPct, 1) }}</dd></div><div><dt>相对概念中位数</dt><dd>{{ theme.relativeStrengthPct === null ? '未取得' : `${theme.relativeStrengthPct > 0 ? '+' : ''}${theme.relativeStrengthPct.toFixed(2)} 个百分点` }}</dd></div><div><dt>概念成交额占比</dt><dd>{{ themePercent(theme.amountSharePct, 2) }}</dd></div></dl>
            <p>成分核验 {{ theme.coverage.validCount ?? '未知' }} / {{ theme.coverage.expectedCount ?? '未知' }} 只 · {{ theme.coverage.complete ? '完整' : '待补齐' }}</p>
            <p v-if="theme.feedbackPenalty > 0" class="theme-feedback-adjustment">此前多日走弱反馈：排序扣减 {{ theme.feedbackPenalty.toFixed(3) }}</p>
            <details class="sk-help-details"><summary>排序依据与来源</summary><p>热度排序值 {{ theme.heatScore === null ? '未取得' : theme.heatScore.toFixed(3) }}（0—1），不是上涨概率。</p><p v-if="theme.explanation">{{ theme.explanation }}</p><p>题材源时间 {{ formatTime(theme.sourceTime) }}</p></details>
            </details>
          </article>
        </div>
        <details v-if="themeBoard.themes.length > themeBoard.cards.length" class="sk-help-details theme-missed"><summary>题材排行 · {{ themeBoard.themes.length }} 个已记录题材</summary><p>显示全榜前 {{ themeBoard.rankedPreview.length }} 个；主线资格还需核验完整成分、上涨广度与相对强度。</p><div class="theme-table-wrap"><table class="theme-review-table"><thead><tr><th>排名 / 题材</th><th>当日涨跌</th><th>上涨占比</th><th>状态</th></tr></thead><tbody><tr v-for="theme in themeBoard.rankedPreview" :key="theme.id"><td>#{{ theme.rank ?? '—' }} {{ theme.name }}</td><td>{{ themePercent(theme.changePct, 2, true) }}</td><td>{{ themePercent(theme.breadthPct, 1) }}</td><td>{{ theme.selected ? '本轮主线' : theme.coverage.complete ? '观察' : '成分待补齐' }} · {{ theme.stage }}</td></tr></tbody></table></div></details>
        <p v-if="!themeBoard.selected.length" class="theme-empty" role="status">{{ themeBoard.emptyMessage }}</p>
        <details class="sk-help-details"><summary>数据口径与缺口</summary><p v-for="gap in themeBoard.gaps" :key="gap" class="theme-gap">{{ gap }}</p><p class="theme-source">{{ themeBoard.scope }}</p></details>
      </section>
      <section v-if="Array.isArray(adaptive.nextDayWatchlist)" class="focus-stocks" aria-label="涨停前观察">
        <div class="theme-section-heading"><div><h3>涨停前观察 · {{ firstBoardPicks.length }} 只</h3><p>观察下一交易日是否冲板。入列时须当日未触板，且涨停价以下有卖单。</p></div><n-button size="small" secondary @click="openRecommendationRecords">同轮记录</n-button></div>
        <div v-if="firstBoardPicks.length" class="focus-list">
          <article v-for="pick in firstBoardPicks" :key="codeOf(pick)" class="focus-stock">
            <div class="focus-stock-heading"><div><strong>{{ nameOf(pick) }}</strong><code>{{ codeOf(pick) }}</code></div><span>观察日 {{ pick.nextDaySignal.targetSession }}</span></div>
            <p>信号价 ¥{{ observationPrice(pick.nextDaySignal.referencePrice) }} · 当时卖一 ¥{{ observationPrice(pick.nextDaySignal.limitEntry.askPrice) }}（{{ pick.nextDaySignal.limitEntry.askVolumeShares }} 股）</p>
            <p>截至信号时最高 ¥{{ observationPrice(pick.nextDaySignal.limitEntry.sessionHigh) }} · 当日涨停价 ¥{{ observationPrice(pick.nextDaySignal.limitEntry.limitUp) }}</p>
            <p v-if="pick.nextDaySignal.branches?.length">{{ pick.nextDaySignal.branches.join(' · ') }}</p>
            <p class="theme-source">{{ quoteSourceLabel(pick.nextDaySignal.limitEntry.bookSource) }} · 盘口 {{ formatTime(pick.nextDaySignal.limitEntry.bookSourceTime) }} · 扫描时参考</p>
            <n-button size="small" secondary @click="openKline(pick)">图表</n-button>
          </article>
        </div>
        <p v-else class="theme-empty">这一轮没有同时留存未触板和有效卖盘证据的前瞻候选。</p>
      </section>
      <section class="focus-stocks" aria-label="重点股票">
        <div class="theme-section-heading"><div><h3>{{ viewingHistory ? '重点股票 · 历史记录' : '重点股票 · 题材观察' }}</h3><p>跟踪题材事件相关的股票。</p></div><n-tag size="small" :bordered="false">{{ focusIdeas.length }} 只</n-tag></div>
        <div v-if="focusIdeas.length" class="focus-list">
          <article v-for="stock in focusIdeas" :key="stock.code" class="focus-stock">
            <div class="focus-stock-heading"><div><strong>{{ stock.name }}</strong><code>{{ stock.code }}</code><span v-if="stock.themeName" class="focus-theme">{{ stock.themeName }}<template v-if="stock.theme?.leaderRank"> · 题材内第 {{ stock.theme.leaderRank }}</template></span></div><n-tag size="small" :type="stock.conditionsMet ? 'success' : 'warning'" :bordered="false">{{ stock.statusLabel }}</n-tag></div>
            <div class="focus-stock-body"><div><div class="focus-price"><strong>{{ stock.price === null ? '未取得' : `¥${stock.price.toFixed(2)}` }}</strong><span>{{ themePercent(stock.changePct, 2, true) }}</span></div><p>{{ stock.reason || '原记录未保存具体研究理由，查看详情核验。' }}</p><p v-if="stock.pending.length" class="focus-pending">等待：{{ stock.pending.slice(0, 2).join('；') }}</p><p class="theme-source">{{ stock.quoteLabel }} · {{ quoteSourceLabel(stock.source) }} · {{ formatTime(stock.sourceTime) }}</p></div><div class="focus-actions"><n-button size="small" secondary @click="addWatch(stock)">自选</n-button><n-button size="small" secondary @click="openKline(stock)">图表</n-button></div></div>
            <details v-if="stock.confirmed.length || stock.pending.length || stock.risks.length" class="sk-help-details"><summary>已确认条件与风险</summary><p v-for="item in stock.confirmed" :key="`confirmed-${item}`">已确认：{{ item }}</p><p v-for="item in stock.pending" :key="`pending-${item}`">待确认：{{ item }}</p><p v-for="item in stock.risks" :key="`risk-${item}`">风险：{{ item }}</p></details>
          </article>
        </div>
        <p v-else class="theme-empty" role="status">{{ benchmarkStocks.length || unverifiedFocus.length ? '本轮题材关联股中，没有核实到尚未触板且有卖盘的股票。' : marketBrief.emptyMessage }}</p>
        <details v-if="benchmarkStocks.length" class="sk-help-details"><summary>题材风向标 · 已触板 {{ benchmarkStocks.length }} 只</summary>
          <p v-for="stock in benchmarkStocks" :key="stock.code">{{ stock.name }} {{ stock.code }} · {{ stock.limitEntry.status === 'at_limit' ? '扫描时已涨停' : '当日触板后回落' }} · 当时报价 ¥{{ observationPrice(stock.price) }} · 涨停价 ¥{{ observationPrice(stock.limitEntry.limitUp) }} · {{ formatTime(stock.sourceTime) }}</p>
        </details>
        <details v-if="unverifiedFocus.length" class="sk-help-details"><summary>题材跟踪 · 盘口待核验 {{ unverifiedFocus.length }} 只</summary>
          <p v-for="stock in unverifiedFocus" :key="stock.code">{{ stock.name }} {{ stock.code }} · {{ stock.limitEntry.reason }} · {{ formatTime(stock.sourceTime) }}</p>
        </details>
        <p class="theme-source">观察名单不代表已满足买入条件；报价过期后保留为扫描参考，交易前需重新核验。</p>
        <details v-if="marketBrief.gaps.length" class="sk-help-details"><summary>本轮观察数据缺口</summary><p v-for="gap in marketBrief.gaps" :key="gap">{{ gap }}</p></details>
      </section>
      <section class="focus-stocks" aria-label="本轮推荐">
        <div class="theme-section-heading"><div><h3>{{ publication ? '本轮推荐 · ' + rankedPicks.length + ' 只' : '本轮推荐 · 未留存发布清单' }}</h3><p>扫描时间 {{ formatTime(adaptive.generatedAt || result.generatedAt) }}</p></div><n-button size="small" secondary @click="openRecommendationRecords">查看同轮记录</n-button></div>
        <div v-if="rankedPicks.length" class="history-candidates"><n-tag v-for="stock in rankedPicks" :key="stock.code" :bordered="false">第 {{ stock.rank }} 名 · {{ stock.name }} · {{ stock.code }}</n-tag></div>
      </section>
      <section class="theme-feedback" aria-label="题材每日反馈">
        <div class="theme-section-heading"><div><h3>{{ feedbackHeading }}</h3><p>{{ activeFeedback.sourceDay ? `观察日 ${activeFeedback.sourceDay}` : '等待首次有效扫描与收盘核验' }} · 更新 {{ formatTime(activeFeedback.asOf) }}</p></div><n-tag size="small" :type="activeFeedback.available ? 'info' : 'warning'" :bordered="false">{{ activeFeedback.statusLabel }}</n-tag></div>
        <p v-if="activeFeedback.summary" class="theme-feedback-summary">{{ activeFeedback.summary }}</p>
        <div v-if="themeFeedback.marketBriefFeedback?.rows.length" class="theme-table-wrap">
          <table class="theme-review-table"><thead><tr><th>重点观察股</th><th>首次参考 → 收盘</th><th>观察后变化</th><th>核验情况</th></tr></thead><tbody>
            <tr v-for="item in themeFeedback.marketBriefFeedback.rows" :key="item.code"><td>{{ item.name || item.code }} <code>{{ item.code }}</code></td><td>{{ item.referencePrice === null ? '未取得' : `¥${item.referencePrice.toFixed(2)}` }} → {{ item.closePrice === null ? '待核验' : `¥${item.closePrice.toFixed(2)}` }}</td><td>{{ themePercent(item.changePct, 2, true) }}</td><td>{{ item.gaps.join('；') || (item.changePct === null ? '证据待补齐' : '已核验价格变化') }}<small v-if="item.closeQuote?.source" class="theme-source"> · {{ item.closeQuote.source }}<template v-if="item.closeQuote.day"> · {{ item.closeQuote.day }}</template><template v-if="item.closeQuote.observed_at"> · 取证 {{ formatTime(item.closeQuote.observed_at) }}</template></small></td></tr>
          </tbody></table>
        </div>
        <details v-if="themeFeedback.themes.length" class="sk-help-details"><summary>完整题材反馈 · {{ themeFeedback.themes.length }} 个题材</summary>
        <div v-if="themeFeedback.themes.length" class="theme-grid">
          <article v-for="theme in themeFeedback.themes" :key="theme.id" class="theme-card">
            <div class="theme-card-heading"><strong>{{ theme.name || theme.id }}</strong><span>{{ theme.status === 'sample_only' ? '样本观察' : theme.continuationLabel }}</span></div>
            <details class="sk-help-details"><summary>选股偏差与核验明细</summary>
            <p v-if="theme.scopeLabel">{{ theme.scopeLabel }}</p>
            <dl class="theme-metrics"><div><dt>{{ theme.status === 'sample_only' ? '候选样本平均变化' : '冻结成分平均变化' }}</dt><dd>{{ themePercent(theme.meanObservationChangePct, 2, true) }}</dd></div><div><dt>首轮入选组变化</dt><dd>{{ themePercent(theme.selectedMeanChangePct, 2, true) }}</dd></div><div><dt>{{ theme.status === 'sample_only' ? '上涨样本占比' : '上涨成员占比' }}</dt><dd>{{ themePercent(theme.positiveMemberPct, 1) }}</dd></div><div><dt>{{ theme.status === 'sample_only' ? '核验样本' : '核验成分' }}</dt><dd>{{ theme.observedCount ?? '未知' }} / {{ theme.memberCount ?? '未知' }} 只</dd></div></dl>
            <p v-if="theme.referenceAt">首轮冻结 {{ formatTime(theme.referenceAt) }}<template v-if="theme.laterSelectedCodes?.length"> · 后来入选 {{ theme.laterSelectedCodes.length }} 只，不计为当日漏选</template></p>
            </details>
            <p v-for="(reason, index) in theme.attributions" :key="`${reason.code}-${index}`">{{ reason.label }}<template v-if="reason.evidence"> · {{ reason.evidence }}</template></p>
          </article>
        </div>
        </details>
        <details class="sk-help-details"><summary>反馈详情 · 漏选对照、调整与数据缺口</summary>
        <details v-if="themeFeedback.missedLeaders.length" class="sk-help-details theme-missed"><summary>漏选强股对照 · {{ themeFeedback.missedLeaders.length }} 只</summary><p>仅比较当时已经冻结的候选与对照，未扫描的全市场股票不在此统计中；后续上涨不代表当时满足买入条件。</p><div class="theme-table-wrap"><table class="theme-review-table"><thead><tr><th>股票</th><th>参考价后变化</th><th>当时状态</th><th>反馈</th></tr></thead><tbody><tr v-for="item in themeFeedback.missedLeaders" :key="`${item.themeId}-${item.code}`"><td>{{ item.name || item.code }} <code>{{ item.code }}</code></td><td>{{ themePercent(item.observationChangePct, 2, true) }}</td><td>{{ item.researched ? '已研究，未入选' : '已留对照，未深研' }}</td><td>{{ item.label || '查看原始扫描条件' }}</td></tr></tbody></table></div></details>
        <p v-if="themeFeedback.adjustments.length" class="theme-feedback-adjustment">下一轮已提供 {{ themeFeedback.adjustments.length }} 个题材的轻微降权依据，具体扣减见对应题材卡；当前强度与数据准入仍独立核验。</p>
        <p v-else class="theme-source">本轮未提供有效降权；新结果继续积累，不根据单日涨跌改写排序权重。</p>
        <p v-if="themeFeedback.unobservedThemeCount" class="theme-source">另有 {{ themeFeedback.unobservedThemeCount }} 个非主线题材没有完整成分观察，本页未将它们计为选股成败。</p>
        <p v-for="gap in themeFeedback.gaps" :key="gap" class="theme-gap">{{ gap }}</p><p v-for="gap in themeFeedback.marketBriefFeedback?.gaps || []" :key="`brief-${gap}`" class="theme-gap">{{ gap }}</p>
        </details>
        <p class="theme-source">{{ activeFeedback.meaning }}</p>
      </section>
      <details class="picks-more-details sk-help-details" :open="moreDetailsOpen" @toggle="moreDetailsOpen=$event.target.open">
        <summary>查看详情 · 完整推荐、资金核验与研究记录</summary>
      <details v-if="marketBrief.mainlines.length && themeBoard.supplied" class="sk-help-details"><summary>完整概念榜与成分核验</summary>
      <section class="theme-board" aria-label="完整题材证据">
        <div class="theme-section-heading"><div><h3>{{ themeBoard.title }}</h3><p>先确认热门题材，再比较核心股票与入场位置。</p></div><n-tag size="small" :type="themeBoard.fresh ? 'info' : 'warning'" :bordered="false">{{ themeBoard.stateLabel }}</n-tag></div>
        <p class="theme-source">来源 {{ themeBoard.source || '未记录' }} · 行情源时间 {{ formatTime(themeBoard.sourceTime) }}</p>
        <div v-if="themeBoard.themes.length" class="theme-grid">
          <article v-for="theme in themeBoard.cards" :key="theme.id" class="theme-card" :class="{ 'theme-selected': theme.selected }">
            <div class="theme-card-heading"><strong>#{{ theme.rank ?? '—' }} {{ theme.name }}</strong><n-tag size="small" :type="theme.selected ? 'info' : 'default'" :bordered="false">{{ theme.selected ? '本轮主线' : '观察' }} · {{ theme.stage }}</n-tag></div>
            <p>当日 {{ themePercent(theme.changePct, 2, true) }} · 上涨家数 {{ themePercent(theme.breadthPct, 1) }} · {{ theme.stage }}</p>
            <details class="sk-help-details"><summary>题材强度与完整证据</summary>
            <dl class="theme-metrics"><div><dt>当日涨跌</dt><dd>{{ themePercent(theme.changePct, 2, true) }}</dd></div><div><dt>上涨家数占比</dt><dd>{{ themePercent(theme.breadthPct, 1) }}</dd></div><div><dt>相对概念中位数</dt><dd>{{ theme.relativeStrengthPct === null ? '未取得' : `${theme.relativeStrengthPct > 0 ? '+' : ''}${theme.relativeStrengthPct.toFixed(2)} 个百分点` }}</dd></div><div><dt>概念成交额占比</dt><dd>{{ themePercent(theme.amountSharePct, 2) }}</dd></div></dl>
            <p>成分核验 {{ theme.coverage.validCount ?? '未知' }} / {{ theme.coverage.expectedCount ?? '未知' }} 只 · {{ theme.coverage.complete ? '完整' : '待补齐' }}</p>
            <p v-if="theme.feedbackPenalty > 0" class="theme-feedback-adjustment">此前多日走弱反馈：排序扣减 {{ theme.feedbackPenalty.toFixed(3) }}</p>
            <details class="sk-help-details"><summary>排序依据与来源</summary><p>热度排序值 {{ theme.heatScore === null ? '未取得' : theme.heatScore.toFixed(3) }}（0—1），不是上涨概率。</p><p v-if="theme.explanation">{{ theme.explanation }}</p><p>题材源时间 {{ formatTime(theme.sourceTime) }}</p></details>
            </details>
          </article>
        </div>
        <details v-if="themeBoard.themes.length > themeBoard.cards.length" class="sk-help-details theme-missed"><summary>题材排行 · {{ themeBoard.themes.length }} 个已记录题材</summary><p>显示全榜前 {{ themeBoard.rankedPreview.length }} 个；主线资格还需核验完整成分、上涨广度与相对强度。</p><div class="theme-table-wrap"><table class="theme-review-table"><thead><tr><th>排名 / 题材</th><th>当日涨跌</th><th>上涨占比</th><th>状态</th></tr></thead><tbody><tr v-for="theme in themeBoard.rankedPreview" :key="theme.id"><td>#{{ theme.rank ?? '—' }} {{ theme.name }}</td><td>{{ themePercent(theme.changePct, 2, true) }}</td><td>{{ themePercent(theme.breadthPct, 1) }}</td><td>{{ theme.selected ? '本轮主线' : theme.coverage.complete ? '观察' : '成分待补齐' }} · {{ theme.stage }}</td></tr></tbody></table></div></details>
        <p v-if="!themeBoard.selected.length" class="theme-empty" role="status">{{ themeBoard.emptyMessage }}</p>
        <details class="sk-help-details"><summary>数据口径与缺口</summary><p v-for="gap in themeBoard.gaps" :key="gap" class="theme-gap">{{ gap }}</p><p class="theme-source">{{ themeBoard.scope }}</p></details>
      </section>
      </details>
      <div v-if="result.adaptive" class="adaptive-summary scan-list-summary" aria-label="本轮名单概览">
        <div><b>本轮名单</b><span v-if="opportunities.available">机会精选 {{ opportunities.cards.length }} 只</span><span v-if="premarketView.current">集合竞价 / 开盘预案 {{ premarketPicks.length }} 只</span><span v-else>{{ isDailyPrimary ? '日线条件推荐' : primaryContractKnown ? opportunities.available ? '模型验证精选' : '主推荐' : '旧版候选' }} {{ adaptivePicks.length }} 只</span><span v-if="hasDailyObservation">日线观察 {{ dailyPicks.length }} 只</span><span>研究观察 {{ nextDayWatchlist.length + nextDayContinuationWatchlist.length }} 只（潜伏 {{ nextDayWatchlist.length }} / 延续 {{ nextDayContinuationWatchlist.length }}）</span></div>
        <small>本轮生成 {{ formatTime(adaptive.generatedAt || result.generatedAt) }}</small>
      </div>
      <p v-if="result.displayEvidenceMode === 'summary'" class="opportunity-intro">当前展示证据摘要；完整研究证据保留在原始扫描记录中。</p>
      <section v-if="premarketView.available" class="premarket-plans" :class="{ 'premarket-historical': premarketView.historical }">
        <div class="adaptive-summary premarket-summary"><div><b>{{ premarketView.current ? '集合竞价 / 开盘预案' : '历史集合竞价 / 开盘预案' }} · {{ premarketPicks.length }} 只</b><n-tag size="small" :type="premarketView.current ? 'info' : 'warning'" :bordered="false">{{ premarketView.phaseLabel }}</n-tag><small>昨夜基准 {{ premarketAssessment.baselineSession || premarketAssessment.baselineAsOf || '未记录' }} · 目标交易日 {{ premarketView.session || '未记录' }}</small></div></div>
        <p v-if="premarketView.historical" class="premarket-notice" role="status">此预案已结束或正在历史回看，不是当前交易指示。09:35 起以新一轮盘中核验结果为准；以下价格和条件只保留当时记录。</p>
        <p v-else class="premarket-notice">按照最近已完成交易日的趋势、压力与支撑准备条件，结合当时报价核验开盘位置。条件预案未通过盘中准入，不代表已成交。</p>
        <div class="quote-coverage"><span>生成 {{ formatTime(premarketAssessment.decisionAt || premarketAssessment.asOf) }}</span><span>生成阶段 {{ premarketAssessment.phaseLabel || premarketAssessment.marketPhase?.label || '未记录' }}</span><span>预案有效至 {{ formatTime(premarketAssessment.expiresAt || premarketAssessment.marketPhase?.validUntil) }}</span><span>日线基准可用 {{ premarketAssessment.dailyUsableCount ?? '未知' }} / 检查 {{ premarketAssessment.researchedCount ?? '未知' }} 只</span><span v-if="premarketView.current">当前报价核验 {{ currentPremarketQuoteCount }}/{{ premarketPicks.length }} 只 · 30 秒内</span></div>
        <p class="premarket-data-gap">{{ premarketText(premarketAssessment.auctionDataGaps, '普通报价未包含可核验的竞价虚拟匹配价、匹配量和未匹配委托，竞价强度未确认。') }}</p>
        <details v-if="premarketExclusions" class="sk-help-details picks-method"><summary>本轮预案筛查</summary><p>{{ premarketExclusions }}</p></details>
        <div v-if="premarketCards.length" class="pick-grid">
          <n-card v-for="({ pick, quoteState, planLabel }, index) in premarketCards" :key="`premarket-${codeOf(pick)}`" size="small" :bordered="false" class="pick-card premarket-card">
            <template #header><div class="pick-title"><b>{{ index + 1 }}</b><strong>{{ nameOf(pick) }}</strong><code>{{ codeOf(pick) }}</code><n-tag size="small" :bordered="false" :type="premarketView.current && pick.planStatus !== 'avoid_chasing' ? 'info' : 'warning'">{{ planLabel }}</n-tag></div></template>
            <div class="pick-body">
              <p class="premarket-reason">{{ pick.selectionReasons?.[0] || '查看上一交易日结构与开盘条件' }}</p>
              <div class="pick-quote"><strong>¥{{ observationPrice(pick.price ?? pick.referencePrice) }}</strong><span>{{ quoteState.priceLabel }}</span></div>
              <div class="quote-evidence"><b>{{ quoteState.label }}</b><br/>{{ pick.referencePriceKind === 'previous_close' ? `日线来源 ${pick.baselineSource || '未记录'} · ${pick.baselineAsOf || '未记录'}` : `报价来源 ${quoteSourceLabel(pick.quote?.source || pick.source)} · 源时间 ${formatTime(quoteState.sourceTime)}` }}</div>
              <div class="premarket-levels"><div><span>昨收</span><b>¥{{ observationPrice(pick.dailyLastClose) }}</b></div><div><span>支撑</span><b>¥{{ observationPrice(pick.support) }}</b></div><div><span>历史压力</span><b>{{ pick.resistance == null ? '未取得' : `¥${observationPrice(pick.resistance)}` }}</b></div><div><span>延续观察位</span><b>¥{{ observationPrice(pick.triggerPrice) }}</b></div></div>
              <p><span>条件触发</span>{{ premarketText(pick.triggerCondition || pick.entryPlan?.trigger) }}</p>
              <p><span>不追条件</span>{{ premarketText(pick.noChaseCondition || pick.noChase || pick.entryPlan?.noChase, '高开远离支撑需重新评估；一字封板且无可买成交时不追。') }}</p>
              <p><span>失效条件</span>{{ premarketText(pick.invalidCondition || pick.invalidations || pick.entryPlan?.invalidations) }}</p>
              <p v-if="pick.openingTradeObserved"><span>开盘核验</span>当时已观察开盘价 ¥{{ observationPrice(pick.openingPrice) }} · 高低开 {{ observationChange(pick.openingGapPct) }}；不等于竞价匹配确认。</p>
              <details class="sk-help-details pick-details"><summary>昨夜依据与数据缺口</summary>
                <p v-for="reason in pick.selectionReasons || []" :key="reason"><span>入选依据</span>{{ reason }}</p>
                <p><span>ATR14</span>¥{{ observationPrice(pick.atr14) }} · 历史波动尺度</p>
                <p><span>基准来源</span>{{ pick.baselineSource || '未记录' }} · {{ pick.baselineAsOf || '未记录' }}</p>
                <p v-for="gap in pick.dataGaps || []" :key="gap"><span>待核验</span>{{ gap }}</p>
                <p v-for="risk in pick.risks || []" :key="risk"><span>风险</span>{{ risk }}</p>
                <p><span>预案含义</span>上一交易日结构与开盘条件尚需验证；排列顺序不是胜率，不提供已验证收益预测。</p>
              </details>
            </div>
            <template #footer><n-space justify="end"><n-button size="small" secondary @click="addWatch(pick)">自选</n-button><n-button size="small" type="primary" @click="openKline(pick)">图表</n-button></n-space></template>
          </n-card>
        </div>
        <div v-else class="primary-empty" role="status"><p>{{ premarketAssessment.message || '本轮没有满足昨夜趋势、日线时效与风险条件的预案候选。' }}</p><p>本时段不要求当日分钟信号；候选为空时请查看日线覆盖与风险检查结果。</p></div>
        <p class="premarket-footnote">预案截止 09:35（北京时间）。A股 T+1 持有风险仍适用，支撑和压力不保证成交或收益。</p>
      </section>
      <section v-if="opportunities.available" class="opportunity-section" aria-label="机会精选">
        <div class="adaptive-summary"><div><b>{{ opportunities.title }}</b><n-tag size="small" type="info" :bordered="false">{{ opportunities.cards.length }} 只 · 独立研究推荐</n-tag><small>本轮 {{ formatTime(adaptive.generatedAt || result.generatedAt) }}</small></div><n-button size="small" secondary @click="openRecommendationRecords">查看本轮推荐记录</n-button></div>
        <p class="opportunity-intro">{{ opportunities.introduction }}</p>
        <div v-if="opportunities.cards.length" class="pick-grid opportunity-grid">
          <n-card v-for="(card, index) in opportunities.cards" :key="`opportunity-${codeOf(card.pick)}`" size="small" :bordered="false" class="pick-card opportunity-card" :class="{ 'opportunity-historical': !card.current }">
            <template #header><div class="pick-title"><b>{{ index + 1 }}</b><strong>{{ nameOf(card.pick) }}</strong><code>{{ codeOf(card.pick) }}</code><n-tag size="small" :bordered="false" :type="card.channel === 'E' ? 'info' : 'success'">{{ card.grade }} · {{ card.channelLabel }}</n-tag></div></template>
            <div class="pick-body">
              <p v-if="card.theme" class="theme-stock-identity"><span>所属主线</span>{{ card.theme.name }} · 题材第 {{ card.theme.rank ?? '—' }}<template v-if="card.theme.leaderRank !== null"> · 题材内第 {{ card.theme.leaderRank }}</template> · {{ card.theme.stage }}</p>
              <div class="pick-quote"><strong>{{ card.price === null ? '未取得' : `¥${card.price.toFixed(2)}` }}</strong><span>扫描参考价</span></div>
              <div class="quote-evidence"><b>{{ card.quoteLabel }}</b><br/>来源 {{ quoteSourceLabel(card.source) }} · 源时间 {{ formatTime(card.sourceTime) }}</div>
              <div v-if="card.isFlowStrategy" class="opportunity-flow-metrics">
                <p><span>个股30分钟净额</span>{{ card.funding.stock.netFlowCny === null ? '未取得' : `${dailyValue(card.funding.stock.netFlowCny / 10000)} 万元` }} · 净额/成交额 {{ card.funding.stock.netFlowRatio === null ? '未取得' : `${dailyValue(card.funding.stock.netFlowRatio * 100)}%` }}</p>
                <p><span>板块30分钟净额</span>{{ card.funding.sector.sectorName || '板块待核验' }} · {{ card.funding.sector.netFlowCny === null ? '未取得' : `${dailyValue(card.funding.sector.netFlowCny / 10000)} 万元` }} · 净额/成交额 {{ card.funding.sector.netFlowRatio === null ? '未取得' : `${dailyValue(card.funding.sector.netFlowRatio * 100)}%` }}</p>
                <p><span>板块资金覆盖</span>{{ card.funding.sector.usablePeers ?? '未知' }} / {{ card.funding.sector.totalPeers ?? '未知' }} 只 · {{ card.funding.sector.coverageFraction === null ? '比例未知' : `${dailyValue(card.funding.sector.coverageFraction * 100, 1)}%` }}<template v-if="card.funding.sector.excludedSelf">（剔除自身）</template></p>
                <p><span>30分钟持续性</span>净流入分钟占比 {{ card.funding.stock.positiveMinuteFraction === null ? '未取得' : `${dailyValue(card.funding.stock.positiveMinuteFraction * 100, 1)}%` }} · 路径效率 {{ dailyValue(card.pathEfficiency30m) }} · 区间涨跌 {{ card.netReturn30mPct === null ? '未取得' : `${dailyValue(card.netReturn30mPct)}%` }}</p>
                <p><span>入场位置</span>距结构低点 {{ card.entryRiskAtr === null ? '未取得' : `${dailyValue(card.entryRiskAtr)} ATR` }}<template v-if="card.structuralLow30m !== null"> · 结构低点 ¥{{ card.structuralLow30m.toFixed(2) }}</template></p>
              </div>
              <p><span>{{ card.isFlowStrategy ? '资金与趋势依据' : '保存时依据' }}</span>{{ card.supports.join('；') || '本轮未记录支持证据' }}</p>
              <p><span>未确认项</span>{{ card.missing.join('；') || '本轮未列出额外缺口；不代表所有指标已确认' }}</p>
              <p v-if="card.counterEvidence.length"><span>反向证据</span>{{ card.counterEvidence.join('；') }}</p>
              <p><span>失效条件</span>{{ card.invalidation.join('；') || '具体失效条件未记录，需继续核验' }}</p>
              <p><span>T+1风险</span>当日新买通常不能当日卖出；盘中失效条件不等于当日可执行止损，仍需承担隔夜风险。</p>
              <details class="sk-help-details pick-details"><summary>{{ card.isFlowStrategy ? '资金源时、排序与买窗' : '首次发现、买窗与剩余空间' }}</summary>
                <p><span>首次发现</span>{{ formatTime(card.firstDetectionAt) }}<template v-if="card.firstDetectionPrice !== null"> · 参考 ¥{{ card.firstDetectionPrice.toFixed(2) }}</template></p>
                <p><span>真实触发</span>{{ card.triggerAt ? formatTime(card.triggerAt) : '未核验，未将发现时间当成触发时间' }}</p>
                <p><span>正常买窗</span>{{ card.buyWindow.status === 'observed' ? '扫描时观察到正常卖盘，不等于实际成交' : card.buyWindow.status === 'unavailable' ? '扫描时未发现正常买窗' : '未核验' }}<template v-if="card.buyWindow.askPrice != null"> · 卖盘参考 ¥{{ observationPrice(card.buyWindow.askPrice) }}</template></p>
                <p><span>买窗源时间</span>{{ formatTime(card.buyWindow.sourceTime) }}</p>
                <p><span>剩余空间</span>{{ card.spaceStatus === 'observed' && card.remainingSpacePct !== null ? `${card.remainingSpacePct.toFixed(2)}% · 已记录结构参考` : '未取得足够结构证据，不生成目标价' }}</p>
                <template v-if="card.isFlowStrategy">
                  <p><span>个股资金源时</span>{{ quoteSourceLabel(card.funding.stock.source) }} · {{ formatTime(card.funding.stock.windowStart) }} 至 {{ formatTime(card.funding.stock.sourceTime) }} · {{ card.funding.stock.observed ? '完整30分钟窗口' : '窗口未核验' }}</p>
                  <p><span>板块资金源时</span>{{ quoteSourceLabel(card.funding.sector.source) }} · {{ formatTime(card.funding.sector.windowStart) }} 至 {{ formatTime(card.funding.sector.sourceTime) }} · {{ card.funding.sector.observed ? '完整30分钟窗口' : '窗口未核验' }}</p>
                  <p><span>板块资金广度</span>正净流入成分占比 {{ card.funding.sector.positiveMemberFraction === null ? '未取得' : `${dailyValue(card.funding.sector.positiveMemberFraction * 100, 1)}%` }} · 最大单股正净流入贡献 {{ card.funding.sector.topPositiveFraction === null ? '未取得' : `${dailyValue(card.funding.sector.topPositiveFraction * 100, 1)}%` }}</p>
                  <p><span>{{ card.isThemeStrategy ? '股内排序指标' : '等权排序指标' }}</span>{{ card.rankingComposite === null ? '未记录' : card.rankingComposite.toFixed(3) }}（0—1）；{{ card.isThemeStrategy ? '先按题材主线排序，再比较题材内核心股票；' : '' }}只表示本轮合格池内的相对排序，不代表上涨概率或已验证收益。</p>
                  <p v-for="component in card.rankingComponents" :key="component.key"><span>{{ component.label }}</span>原值 {{ dailyValue(component.rawValue, 4) }}<template v-if="component.peerUnit === 'unique_sector'"> · 板块中位值 {{ dailyValue(component.rankValue, 4) }}</template> · {{ component.direction === 'lower' ? '越低排序越优' : '越高排序越优' }} · 分位 {{ dailyValue(component.percentile, 3) }} · 权重 {{ component.weight === null ? '未记录' : `${dailyValue(component.weight * 100, 0)}%` }} · {{ component.peerUnit === 'unique_sector' ? '板块数' : '股票数' }} {{ component.peerCount ?? '未知' }}</p>
                </template>
                <p v-else><span>历史排序含义</span>{{ card.rankScore === null ? '排序分未记录' : `保存时规则排序分 ${card.rankScore.toFixed(1)}` }}；不代表上涨概率或已验证收益。</p>
              </details>
            </div>
            <template #footer><n-space justify="end"><n-button size="small" secondary @click="addWatch(card.pick)">自选</n-button><n-button size="small" type="primary" @click="openKline(card.pick)">图表</n-button></n-space></template>
          </n-card>
        </div>
        <div v-else class="primary-empty" role="status">
          <template v-if="opportunities.fundingStatus">
            <p><b>{{ opportunities.fundingStatus.title }}</b> · {{ opportunities.fundingStatus.message }}</p>
            <p>已研究 {{ opportunities.fundingStatus.researched ?? '未知' }} 只 · 30分钟个股资金窗口可核验 {{ opportunities.fundingStatus.stockWindows ?? '未知' }} / {{ opportunities.fundingStatus.researched ?? '未知' }} 只 · 同窗板块资金窗口可核验 {{ opportunities.fundingStatus.sectorWindows ?? '未知' }} / {{ opportunities.fundingStatus.researched ?? '未知' }} 只（按研究个股计）</p>
            <p v-for="reason in opportunities.fundingStatus.reasons" :key="reason">{{ reason }}</p>
            <p v-if="opportunities.fundingStatus.collection">{{ opportunities.fundingStatus.collection }}</p>
            <p v-if="opportunities.fundingStatus.shortWindow">{{ opportunities.fundingStatus.shortWindow }}</p>
          </template>
          <p v-else>{{ opportunities.message || '本轮没有通过资金、30分钟持续趋势与入场位置检查的机会，已记录线索保留在观察队列。' }}</p>
        </div>
        <details v-if="opportunities.observations.length" class="sk-help-details opportunity-observations"><summary>其他机会与待确认线索 · {{ opportunities.observations.length }} 只</summary><p v-if="opportunities.observations.length > 10" class="opportunity-observation-count">当前展示 {{ visibleOpportunityObservations.length }} / {{ opportunities.observations.length }} 只，按本轮保存顺序。</p><article v-for="card in visibleOpportunityObservations" :key="`opportunity-observation-${codeOf(card.pick)}`"><b>{{ nameOf(card.pick) }} {{ codeOf(card.pick) }} · {{ card.grade }}</b><p>{{ card.supports.join('；') || '支持证据未记录' }}</p><p>待确认：{{ card.missing.join('；') || '继续观察状态变化' }}</p><p v-if="card.counterEvidence.length">反向证据：{{ card.counterEvidence.join('；') }}</p></article><n-button v-if="opportunities.observations.length > 10" size="small" secondary @click="toggleOpportunityObservations">{{ showAllOpportunityObservations ? '收起至前10条' : `查看全部 ${opportunities.observations.length} 条` }}</n-button></details>
        <p class="opportunity-footnote">机会精选独立于下方模型验证精选。价格随时间过期后保留为历史参考；刷新期间保留已保存名单，每轮原始依据可在扫描历史回看。</p>
      </section>
      <section v-if="nextDayQueues.length" class="research-observations" aria-label="研究观察">
      <h3>研究观察 · 不计入主推荐（潜伏 {{ nextDayWatchlist.length }} 只 / 延续 {{ nextDayContinuationWatchlist.length }} 只）</h3>
      <p class="quote-coverage">后台本轮保存的潜伏与延续观察直接显示在这里，并随最新扫描一同更新。以下名单仅供研究，独立保留目标日与数据缺口，不计入主推荐数量。</p>
      <section v-for="queue in nextDayQueues" :key="queue.key" class="next-day-watch" :class="queue.key === 'continuation' ? 'next-day-continuation' : 'next-day-primary'">
        <n-alert v-if="adaptive.nextDayResearch?.retrospectiveProjection" type="warning" :show-icon="false">历史证据重排 · 非当时推荐。{{ adaptive.nextDayResearch.projectionMeaning || '按当时已保存的证据重新排序，不作为当时已经发出的推荐或新规则命中率。' }}</n-alert>
        <div class="adaptive-summary"><div><b>{{ queue.title }} · {{ queue.picks.length }} 只</b><small>目标交易日 {{ queue.picks[0]?.nextDaySignal?.targetSession || '下一交易日' }}</small></div><n-tag size="small" type="warning" :bordered="false">研究观察</n-tag></div>
        <p class="quote-coverage">{{ queue.key === 'first_board' ? '扫描时未触板的潜伏线索；具体涨幅、距模式价与昨日形态依据见每只记录。' : queue.key === 'continuation' ? '这些股票扫描时已触及当日模式限价，单独观察延续，不与未触板潜伏混排。' : '旧版名单保留原样，未事后划分潜伏或延续队列。' }}排序分不是涨停概率，交易条件仍待确认。</p>
        <div class="pick-grid">
          <n-card v-for="(pick, index) in queue.picks" :key="`${queue.key}-${codeOf(pick)}`" size="small" :bordered="false" class="pick-card" :class="queue.key === 'continuation' ? 'next-day-continuation-card' : 'next-day-card'">
            <template #header><div class="pick-title"><b>{{ index + 1 }}</b><strong>{{ nameOf(pick) }}</strong><code>{{ codeOf(pick) }}</code><n-tag size="small" :bordered="false" type="warning">观察分 {{ nextDayScore(pick) }}</n-tag></div></template>
            <div class="pick-body">
              <p class="next-day-reason">{{ pick.nextDaySignal?.reasons?.[0] || '查看本轮保存的量价结构线索' }}</p>
              <div class="pick-quote"><strong>{{ pick.referencePrice == null ? '—' : `¥${Number(pick.referencePrice).toFixed(2)}` }}</strong><span>扫描参考价</span><span :class="Number(nextDayChange(pick)) > 0 ? 'up' : Number(nextDayChange(pick)) < 0 ? 'down' : ''">{{ observationChange(nextDayChange(pick)) }}</span></div>
              <div v-if="pick.quote" class="quote-evidence">{{ quoteEvidence(pick) }}</div>
              <p v-if="pick.nextDaySignal?.branches?.length" class="quote-coverage">结构：{{ pick.nextDaySignal.branches.join(' · ') }}</p>
              <p v-if="pick.nextDaySignal?.queue" class="quote-coverage">{{ nextDayQueueLabel(pick.nextDaySignal) }} · 扫描时{{ nextDayTouchLabel(pick.nextDaySignal) }}<template v-if="pick.nextDaySignal.features?.limitDistancePct != null"> · 距当日模式限价 {{ Number(pick.nextDaySignal.features.limitDistancePct).toFixed(2) }}%</template></p>
              <details class="sk-help-details pick-details"><summary>观察依据与待确认条件</summary>
                <p v-for="reason in pick.nextDaySignal?.reasons || []" :key="reason"><span>线索</span>{{ reason }}</p>
                <p v-for="gap in pick.nextDaySignal?.gaps || []" :key="gap"><span>待确认</span>{{ gap }}</p>
                <p v-for="risk in pick.riskReasons || []" :key="risk"><span>风险</span>{{ risk }}</p>
                <p><span>评分含义</span>{{ pick.nextDaySignal?.scoreMeaning || '用于研究排序，未经胜率校准' }}</p>
                <p v-if="nextDayPredictionSummary(pick.nextDaySignal)"><span>次日事件模型</span>{{ nextDayPredictionSummary(pick.nextDaySignal) }}</p>
                <p><span>证据日期</span>{{ pick.nextDaySignal?.signalSession || '未记录' }} · 目标 {{ pick.nextDaySignal?.targetSession || '下一交易日' }}</p>
                <p><span>交易条件</span>此通道仅用于观察，未给出买入许可；开盘、量价和风险条件仍需重新确认。</p>
              </details>
            </div>
            <template #footer><n-space justify="end"><n-button size="small" secondary @click="addWatch(pick)">自选</n-button><n-button size="small" type="primary" @click="openKline(pick)">图表</n-button></n-space></template>
          </n-card>
        </div>
        <n-empty v-if="queue.key === 'first_board' && !queue.picks.length" description="本轮暂无满足潜伏观察条件的股票。观察队列不补入主推荐。" style="padding:24px 0" />
      </section>
      </section>
      <template v-if="!premarketView.current">
      <n-tabs v-if="(adaptive.profileCandidates || adaptive.dailyProfileCandidates) && (hasDailyEvidence || !isV11)" v-model:value="precisionProfile" type="segment">
        <n-tab-pane name="conservative" tab="稳健 · 财务与回撤" />
        <n-tab-pane name="regular" tab="均衡 · 趋势与买点" />
        <n-tab-pane name="aggressive" tab="激进 · 突破与延续" />
      </n-tabs>
      <p v-if="adaptive.profileCandidates && !isV11 && !isDailyPrimary" class="quote-coverage">三档入场纪律正在验证；盘前只观察，盘中重新确认。</p>
      <details v-if="precisionWatchlist.length && !isDailyPrimary" class="sk-help-details"><summary>等待条件的股票（{{ precisionWatchlist.length }}）</summary>
        <p v-for="pick in precisionWatchlist" :key="codeOf(pick)">{{ nameOf(pick) }}：{{ primaryAdmissionReasons(pick.precisionDecision?.profiles?.[precisionProfile]?.reasons).join('；') }}</p>
      </details>
      <p class="quote-coverage">软件行情 · 本地计算 · 沪深主板非ST。页面可见时每30秒同步后台已完成的扫描，主推荐与研究观察一同更新；点击“刷新扫描”重新选股，成功后以新结果覆盖当前列表。</p>
      <n-alert v-if="isDailyPrimary ? dailyDisplayMessage : adaptive.message" type="warning" :show-icon="false">{{ isDailyPrimary ? dailyDisplayMessage : adaptive.message }}</n-alert>
      <details v-if="adaptive.admissionDiagnostics" class="admission-diagnostics" :open="!isDailyPrimary" :aria-label="isDailyPrimary ? '分钟增强准备情况' : '本轮准入检查'">
        <summary>{{ isDailyPrimary ? '分钟增强准备情况' : '本轮准入检查' }}</summary>
        <p v-if="isDailyPrimary">以下记录分钟增强与上午模型的准备状态。日线条件推荐按已完成日K、报价和披露风险独立筛选。</p>
        <div class="admission-check-grid">
          <div v-for="check in adaptive.admissionDiagnostics.checks || []" :key="check.key" class="admission-check" :class="{ 'check-blocked': check.blocked > 0 }">
            <span>{{ check.label }}</span><b>{{ check.passed }} / {{ check.total }} 只通过</b>
            <small v-if="check.pending > 0" class="check-pending">{{ check.pending }} 只待核验：{{ check.pendingReason || (check.key === 'history' ? '等待当前完整分钟窗口形成，不计为历史缺失' : '等待所需证据形成') }}</small>
            <small v-if="check.blocked">{{ check.action }}</small>
          </div>
        </div>
        <p v-if="!isDailyPrimary">数据、方向及风险同时通过 {{ adaptive.admissionDiagnostics.evidenceAndRiskPassed }} 只 · 模型准入通过 {{ adaptive.admissionDiagnostics.modelAdmissionPassed }} 只 · 最终主推荐 {{ adaptive.admissionDiagnostics.selected }} 只</p>
        <p v-if="!isDailyPrimary && adaptive.admissionDiagnostics.version === 'primary-diagnostics-v3'">模型尚未就绪 {{ adaptive.admissionDiagnostics.modelNotReady }} 只 · 模型收益或风险未通过 {{ adaptive.admissionDiagnostics.modelRejected }} 只 · 买点条件未通过 {{ adaptive.admissionDiagnostics.entryPlanBlocked }} 只</p>
        <p v-else>分钟增强数据与风险通过 {{ adaptive.admissionDiagnostics.evidenceAndRiskPassed }} 只 · 分钟模型准入通过 {{ adaptive.admissionDiagnostics.modelAdmissionPassed }} 只</p>
        <small>{{ adaptive.admissionDiagnostics.countMeaning }}</small>
        <p v-if="adaptive.historyPreparation?.message">历史准备：{{ adaptive.historyPreparation.message }}</p>
        <p v-if="adaptive.historyPreparation?.baselineClock">历史同刻核验时点：{{ formatTime(adaptive.historyPreparation.baselineClock) }}</p>
        <details v-if="adaptive.morningReadiness" class="sk-help-details"><summary>上午模型准备进度</summary>
          <p>{{ adaptive.morningReadiness.message || '各时段独立积累有效样本并验证。' }}</p>
          <div v-for="queue in adaptive.morningReadiness.queues || []" :key="queue.queue"><b>{{ queue.label || queue.queue }}</b><p>{{ queue.message }}</p><p v-if="queue.action">{{ queue.action }}</p></div>
        </details>
      </details>
      <section v-if="primaryReadiness && !isDailyPrimary" class="primary-readiness" aria-label="T+1模型准备状态">
        <b>{{ viewingHistory ? '保存时' : '当前' }} · {{ primaryReadiness.title }}</b>
        <p>{{ primaryReadiness.message }}</p><p>{{ primaryReadiness.sampleProgress }} · {{ primaryReadiness.audit }}</p>
        <p>{{ primaryReadiness.requirement }}</p>
        <p v-if="adaptive.coldStartResearch">{{ primaryReadiness.recording }}</p>
        <p>正式主推荐须通过已验证模型。合格研究对照可以独立积累，待T+1标签核验后进入训练；无需先产生正式推荐。</p>
      </section>
      <details v-if="adaptive.coldStartResearch && !isDailyPrimary" class="sk-help-details" :open="!adaptivePicks.length">
        <summary>冷启动研究对照 · {{ adaptive.coldStartResearch.coldStartControlCount }} 只 · 未构成正式推荐</summary>
        <p>本轮保存时：证据与风险通过 {{ adaptive.coldStartResearch.evidenceEligibleCount }} 只；其中研究买点通过 {{ adaptive.coldStartResearch.entryPlanReadyCount }} 只。</p>
        <p>{{ adaptive.coldStartResearch.meaning }}</p>
        <p v-if="!adaptive.coldStartResearch.items?.length">本轮尚无同时满足证据、风险和研究买点的冷启动对照。</p>
        <div v-for="pick in adaptive.coldStartResearch.items || []" :key="pick.code" class="daily-attack-row">
          <p><b>{{ pick.name }} {{ pick.code }}</b> · 研究对照</p>
          <p>保存时研究区间 ¥{{ dailyValue(pick.minimumPrice) }}–{{ dailyValue(pick.maximumPrice) }} · 失效参考 ¥{{ dailyValue(pick.invalidationPrice) }} · 原有效期至 {{ formatTime(pick.expiresAt) }}</p>
          <p>{{ pick.trainingEligible === true ? '发布时获得训练资格，等待成熟标签核验' : pick.trainingEligible === false ? '未获得训练资格，仅保留审计' : '入池资格尚未核验' }}</p>
        </div>
        <p v-if="adaptive.coldStartResearch.itemsTruncated">仅展示前20只，完整记录保留在本轮审计中。</p>
      </details>
      <div class="adaptive-summary saved-recommendations"><div><b>{{ primaryPicksTitle }}</b><n-tag v-if="snapshotIsOld" size="small" type="warning" :bordered="false">历史结果</n-tag><small>本轮生成 {{ formatTime(adaptive.generatedAt || result.generatedAt) }}</small><small v-if="adaptive.run_id || adaptive.runId">扫描编号 {{ adaptive.run_id || adaptive.runId }}</small></div><n-button v-if="result.adaptive" size="small" secondary @click="openRecommendationRecords">查看推荐与失效记录</n-button><span v-if="loading">扫描中 · 暂时保留原列表</span></div>
      <div class="recommendation-objectives"><p>{{ primaryObjective }}</p><p>T+1持有风险单独评估：A股当日买入通常不能当日卖出，仍须承担隔夜与下一交易日退出风险。当日价格观察不等于可实现收益。</p><p v-if="isDailyPrimary">日线条件尚未经过概率校准。{{ dailyRankMeaning }}；卡片保留本轮日K来源、报价时间和风险条件。</p><p v-else>规则分用于排序，不是上涨概率。刷新只更新本轮证据，首次主推荐的时间和参考价以已保存记录为准。</p></div>
      <p v-if="!isDailyPrimary && (adaptive.morningAssessment?.meaning || adaptive.morningAssessment?.message)" class="quote-coverage">{{ adaptive.morningAssessment.meaning || adaptive.morningAssessment.message }}</p>
      <p v-if="!primaryContractKnown && result.adaptive" class="quote-coverage">旧版快照保留原版本候选；未记录统一准入，不标记为通过当前规则。</p>
      <p v-if="!isDailyPrimary && (adaptive.profilePortfolioPolicies?.[precisionProfile] || adaptive.portfolioPolicy)" class="quote-coverage">{{ portfolioSummary(adaptive.profilePortfolioPolicies?.[precisionProfile] || adaptive.portfolioPolicy) }}</p>
      <p class="quote-coverage">本轮主板初筛 {{ researchCoverage.universe }} 只 · 进入深研 {{ researchCoverage.queued }} 只 · 完成深研 {{ researchCoverage.completed }} 只 · 本档候选 {{ adaptivePicks.length }} 只</p>
      <p v-if="snapshotIsOld" class="quote-coverage">以上为已保存的历史结果，价格与证据截至标注的生成时间；当前页面会同步后台新结果，历史回看可点击“返回当前”。</p>
      <div v-if="quoteCoverageSummary || scheduleSummary" class="quote-coverage"><span v-if="quoteCoverageSummary" title="新鲜表示通过本轮报价时效核验，不代表已成交。">{{ quoteCoverageSummary }}</span><span v-if="scheduleSummary" :title="`北京时间 · 目标 ${adaptive.delivery.target_at} · 实际 ${adaptive.delivery.decision_at || '未记录'}`">{{ scheduleSummary }}</span></div>
      <div v-if="!isDailyPrimary && adaptive.dataQuality?.independent_evidence" class="quote-coverage">
        <span v-if="adaptive.dataQuality?.minute_coverage">有效分钟证据：{{ adaptive.dataQuality.minute_coverage.usable }}/{{ adaptive.dataQuality.minute_coverage.requested }} 只</span>
        <span>20日同刻基准齐全：{{ adaptive.dataQuality.independent_evidence.history_20d_ready }}/{{ adaptive.dataQuality.research_count }} 只</span>
        <span>行业联动确认：{{ adaptive.dataQuality.independent_evidence.sector_confirmed }} 只</span>
        <span>分钟资金数据：{{ adaptive.dataQuality.independent_evidence.fund_source_available }} 只</span>
      </div>
      <details v-if="isDailyPrimary" class="sk-help-details picks-method daily-checks"><summary>日线检查结果与未入选原因</summary><p>可用已完成日K {{ dailyAssessment.dailyUsableCount ?? '未记录' }} / {{ dailyAssessment.researchedCount ?? '未记录' }} 只 · 日线与新鲜报价核验 {{ dailyAssessment.quoteUsableCount ?? '未记录' }} 只 · 财务事件覆盖通过 {{ dailyAssessment.eventCoveragePassedCount ?? '未记录' }} 只</p><p v-for="item in dailyExcluded" :key="item.key">{{ item.label }}：{{ item.count }} 只</p><p v-for="(count, key) in dailyAssessment.profileExcludedCounts?.[precisionProfile] || {}" :key="key">本档 {{ dailyReason(key) }}：{{ count }} 只</p><p>{{ dailyAssessment.meaning || '基于已完成日K、当日报价与披露风险的独立条件筛选。' }}</p><p>各原因可能重叠，不能相加为股票总数。</p></details>
      <details v-else-if="isV11" class="sk-help-details picks-method"><summary>规则与覆盖</summary><p>{{ researchCoverage.description }}</p><p>行情 {{ adaptive.dataQuality?.snapshot_count ?? '未知' }} 只；深研完成表示已逐只核验，缺失和过期证据仍单独记录，不代表全部证据齐全。</p><p>{{ adaptive.marketSummary }}</p><p>算法 {{ adaptive.scoreVersion || adaptive.recommendationLogicVersion || '以单只候选记录为准' }}。</p><p>{{ adaptive.algorithm?.missingFactorPolicy || '缺失处理以该次记录的算法版本为准。' }}</p><p>{{ adaptive.algorithm?.formula || '评分公式以该次记录为准。' }}</p><p>{{ adaptive.algorithm?.profilePolicy }}</p><p>规则参数为待验证初值。通过独立检验的模型才提供预测；数据覆盖不是胜率。研究配置执行市场与行业预算，页面不代表实际成交。</p></details>
      <details v-else class="sk-help-details picks-method"><summary>旧版历史口径</summary><p>{{ modelMix }} · {{ adaptive.modelVersion }}。旧分快照保留用于回看；下一次刷新采用当前规则与证据筛选。</p></details>
      <details v-if="hasDailyEvidence && dailyAuditSummary" class="sk-help-details picks-method"><summary>逐股审计摘要 · 均衡档</summary><p>{{ dailyAuditSummary }}</p><p>{{ dailyAssessment.auditMeaning || '仅记录实际进入深研的股票；不能据此计算全市场漏选率。' }}</p></details>
      <details v-if="hasDailyEvidence && Object.keys(dailyEmotionPanel).length" class="sk-help-details picks-method"><summary>A股市场情绪观察</summary>
        <p>来源 {{ dailyEmotionPanel.source || '未取得' }} · 截至 {{ formatTime(dailyEmotionPanel.asOf) }}</p>
        <p v-if="dailyEmotionPanel.decisionAssessment?.available === false">本轮决策的市场证据保持未知，以下仅保留原记录时点的观测，不视为当前有效确认。</p>
        <p v-else-if="dailyEmotionPanel.decisionAssessment?.available === true">{{ marketBreadthSummary(dailyEmotionPanel.decisionAssessment) }}；核验 {{ formatTime(dailyEmotionPanel.evaluatedAt) }}。</p>
        <p v-for="metric in dailyEmotionMetrics" :key="metric.key">{{ metric.label }}：{{ metric.value }}<template v-if="metric.history"> · {{ metric.history }} · {{ metric.percentile }}</template></p>
        <p v-if="dailyEmotionPanel.emotionDiagnostics?.meaning || dailyEmotionPanel.emotionDiagnostics?.message">{{ dailyEmotionPanel.emotionDiagnostics.meaning || dailyEmotionPanel.emotionDiagnostics.message }}</p>
        <p v-for="gap in dailyEmotionPanel.gaps || []" :key="gap">{{ gap }}</p>
        <p v-for="limit in dailyEmotionPanel.emotionDiagnostics?.interpretationLimits || []" :key="limit">{{ limit }}</p>
        <p>原始情绪指标可在历史不足时保留；缺失值不视为中性。</p>
        <p v-if="dailyEmotionPanel.emotionDiagnostics?.measurementVersion === 'explicit-limit-observations-v2'">涨跌停统计采用已核验的提供方明确限价；无可靠限价及特殊交易状态保持未知。</p>
        <p v-else>本记录未注明限价计量口径，历史统计保留原含义。</p>
      </details>
      <details v-if="hasDailyEvidence && dailyAttackWatchlist.length" class="sk-help-details picks-method"><summary>进攻观察 · {{ dailyAttackWatchlist.length }} 只 · 未确认</summary>
        <p>记录尚未封板的方向性机会，供后续核验；观察身份不构成正式推荐，也不代表随后会涨停。</p>
        <p>{{ dailyRankMeaning }}</p>
        <div v-for="pick in dailyAttackWatchlist" :key="codeOf(pick)" class="daily-attack-row">
          <p><b>#{{ pick.rank }} {{ nameOf(pick) }} {{ codeOf(pick) }}</b> · 观察价 ¥{{ dailyValue(pick.quote?.price) }} · {{ observationChange(pick.quote?.change_pct) }}</p>
          <p>开盘后涨幅 / ATR {{ dailyValue(pick.dailyRankEvidence?.openReturnAtr) }} · 方向效率 {{ dailyValue(pick.dailyRankEvidence?.directionalEfficiency) }} · 20日新高 {{ pick.breakout20 === true ? '已突破' : pick.breakout20 === false ? '未突破' : '未知' }}</p>
          <p v-if="pick.dailyPrimaryReasons?.length">均衡档未通过原因：{{ pick.dailyPrimaryReasons.map(dailyReason).join('；') }}</p>
          <p v-if="pick.marketBreadth">{{ marketBreadthSummary(pick.marketBreadth) }}</p>
          <p v-if="pick.riskFlags?.length">{{ primaryAdmissionReasons(pick.riskFlags).join('；') }}</p>
          <p>截至 {{ formatTime(pick.sourceTime) }} · {{ pick.meaning }}</p>
        </div>
      </details>
      <n-spin :show="loading && !adaptivePicks.length">
        <section v-if="!isDailyPrimary && adaptivePicks.length" class="pick-grid">
          <n-card v-for="{ pick, detail } in adaptiveCards" :key="codeOf(pick)" size="small" :bordered="false" class="pick-card tier-adaptive">
            <template #header><div class="pick-title"><b>{{ pick.rank }}</b><strong>{{ nameOf(pick) }}</strong><code>{{ codeOf(pick) }}</code><n-tag size="small" :bordered="false" type="info">{{ primaryRecommendationState(pick) }}</n-tag></div></template>
            <div class="pick-body">
              <button class="pick-why" @click="showWhy(pick)"><b>为什么入选 · {{ detail.title }}</b><span>{{ detail.reason }}</span><b>查看全部指标与条件 ↗</b></button>
              <div v-if="detail.indicators.some(row => row.value !== '未取得')" class="indicator-highlights"><span v-for="row in detail.indicators.filter(row => row.value !== '未取得').slice(0, 3)" :key="row.key">{{ row.label }} <b>{{ row.value }}</b></span></div>
              <div class="first-reference"><span>首次主推荐 {{ formatTime(firstRecommendationEvidence(pick).time) }}</span><b>{{ firstRecommendationEvidence(pick).price == null ? '参考价未记录' : `参考价 ¥${firstRecommendationEvidence(pick).price.toFixed(2)}` }}</b></div>
              <div class="pick-quote"><strong>{{ pick.referencePrice == null ? '—' : `¥${Number(pick.referencePrice).toFixed(2)}` }}</strong><span>本轮参考价</span><span :class="Number(pick.currentChange) > 0 ? 'up' : Number(pick.currentChange) < 0 ? 'down' : ''">{{ pick.currentChange == null ? '—' : `${Number(pick.currentChange).toFixed(2)}%` }}</span></div>
              <p class="quote-coverage">规则排序 {{ scoreOf(pick) }} 分 · 非概率</p>
              <div v-if="pick.quote" class="quote-evidence" title="北京时间；延迟按采集时间减原始源时间计算。此处为本轮保存的行情快照。">{{ quoteEvidence(pick) }}</div>
              <div v-if="isV11Pick(pick)" class="v11-facts">
                <div><span>Early / MainRise</span><b>{{ factorValue(pick.earlyScore) }} / {{ factorValue(pick.mainRiseScore) }}</b></div>
                <div><span>风险 / 数据覆盖</span><b>{{ factorValue(pick.distributionRisk) }} / {{ percent(pick.dataConfidence ?? pick.confidence, 0) }}</b></div>
                <div><span>同刻历史覆盖</span><b>{{ pick.historicalCoverageDays ?? pick.baselineHistoryDays ?? 0 }} / 20 日</b></div>
                <div><span>价格结构</span><b>{{ pick.observableStructure || '待确认' }}</b></div>
              </div>
              <p v-if="detail.risks.length" class="pick-risk" :title="detail.risks.join('；')"><span>主要风险</span>{{ detail.risks[0] }}</p>
              <p v-else class="pick-risk"><span>主要风险</span>未取得具体风险说明，需进一步核验</p>
              <details class="sk-help-details pick-details"><summary>依据与风险</summary>
                <p v-if="detail.legacyNotice"><span>旧版记录</span>{{ detail.legacyNotice }}</p>
                <p v-if="detail.savedExplanation"><span>原记录说明</span>{{ detail.savedExplanation }}</p>
                <p><span>逻辑版本</span>{{ detail.logicVersion }}</p>
                <p v-if="pick.primaryAdmission"><span>统一准入</span>{{ primaryAdmissionReasons([...(pick.primaryAdmission.missingReasons || []), ...(pick.primaryAdmission.reasons || [])]).join('；') || '本轮通过已记录的准入条件' }}</p>
                <p v-if="pick.primaryAdmission?.warnings?.length"><span>市场风险</span>{{ primaryAdmissionReasons(pick.primaryAdmission.warnings).join('；') }}</p>
                <p v-if="pick.precisionDecision"><span>入场检查</span>{{ primaryAdmissionReasons(pick.precisionDecision.profiles?.[precisionProfile]?.reasons).join('；') }}</p>
                <p v-if="pick.precisionDecision"><span>财务与事件</span>{{ pick.precisionDecision.sourceContext?.gaps?.join('；') || '已取得财报、预告与解禁覆盖；按记录时点核验' }}</p>
                <p v-if="pick.precisionDecision"><span>价格位置</span>MA5乖离 {{ pick.precisionDecision.metrics.biasMa5Pct?.toFixed(2) ?? '未知' }}% · ATR距离 {{ pick.precisionDecision.metrics.atrExtension?.toFixed(2) ?? '未知' }} 倍</p>
                <p><span>研究排序分</span>{{ scoreOf(pick) }} · 不是胜率或收益预测</p>
                <p v-if="pick.dataEligibility"><span>数据资格</span>{{ { formal: '满足历史与关键因子要求', observation: '历史、关键因子或时效未满足，仅观察', insufficient: '历史或关键证据不足' }[pick.dataEligibility.status] || '待核验' }} · {{ pick.scoreStage || '阶段待确认' }}</p>
                <p v-for="(packet, key) in pick.researchFactors || {}" :key="key"><span>{{ { C: '事件催化', G: '历史股性', E: '市场情绪', H: '题材扩散（影子）' }[key] || key }}</span>{{ { observed: '已记录', insufficient: '样本不足', unavailable: '未取得' }[packet.status] || '未取得' }} · {{ packet.gaps?.join('；') || packet.source || '来源见指标证据' }}</p>
                <p v-if="pick.prediction"><span>{{ predictionSummary(pick.prediction).label }}</span>{{ predictionSummary(pick.prediction).detail }}</p><p v-if="pick.plannedWeight != null"><span>研究配置</span>{{ (pick.plannedWeight * 100).toFixed(1) }}% · 按总预算及行业上限分配</p>
                <p v-if="pick.marketRegime"><span>情绪调节</span>{{ { weak: '偏弱', hot: '过热', normal: '正常', unknown: '证据不足，保留基础分' }[pick.marketRegime.state] || '待核验' }} · 研究分系数 {{ pick.marketRegime.multiplier ?? '未取得' }}，不代表实际仓位</p>
                <template v-if="isV11Pick(pick)"><p><span>主升概率</span>{{ calibrationValue(pick, 'mainRiseProbability') }}</p><p><span>预计MFE</span>1日 {{ calibrationValue(pick, 'expectedMFE1') }} · 3日 {{ calibrationValue(pick, 'expectedMFE3') }} · 5日 {{ calibrationValue(pick, 'expectedMFE5') }}</p><p><span>预计MAE</span>1日 {{ calibrationValue(pick, 'expectedMAE1') }} · 3日 {{ calibrationValue(pick, 'expectedMAE3') }} · 5日 {{ calibrationValue(pick, 'expectedMAE5') }}</p></template>
                <template v-if="pick.entryExecution"><p><span>冻结入场计划</span>{{ entryExecutionSummary(pick.entryExecution).label }}</p><p>{{ entryExecutionSummary(pick.entryExecution).detail }}</p><p class="pick-hint">{{ entryExecutionSummary(pick.entryExecution).meaning }}</p></template>
                <p><span>观察周期</span>{{ detail.entryPlan.holdingWindow }}</p>
                <p><span>不追条件</span>{{ detail.entryPlan.noChase }}</p>
                <PickIndicatorEvidence :indicators="detail.indicators" />
                <p v-if="pick.quote"><span>源时间</span>{{ pick.quote.provider_timestamp || pick.quote.source_time || '未知' }}</p>
                <p v-if="pick.quote?.fetched_at"><span>采集时间</span>{{ pick.quote.fetched_at }}</p>
                <p v-if="pick.transition"><span>状态</span>{{ pick.transition }}</p>
                <p v-if="pick.data_quality?.gaps"><span>缺口</span>{{ pick.data_quality.gaps.join('；') }}</p>
                <p v-if="pick.pool"><span>候选池</span>{{ pick.pool }}池 · {{ pick.positioning }}</p>
                <p><span>VWAP</span>{{ pick.vwapState || '未知' }}</p>
                <p><span>历史案例</span><template v-if="historicalRateVisible(pick)">{{ pick.similarHistoryFeedback.rateSampleCount }} 个 · 3日内触板 {{ percent(pick.similarHistoryFeedback.touchWithin3dRate) }}<br/>描述性区间 {{ (pick.similarHistoryFeedback.touchWithin3dInterval95 || []).map(v => percent(v)).join(' – ') }}；未消除案例相关性，不代表当前股票上涨概率。</template><template v-else>{{ pick.similarHistoryFeedback?.message || '历史频率不可用' }}</template></p>
                <p v-if="pick.auctionConfirmation && pick.auctionConfirmation !== 'not_applicable'"><span>竞价</span>{{ pick.auctionConfirmation }}</p>
                <p><span>触发</span>{{ detail.entryPlan.trigger }}</p>
                <p><span>失效</span>{{ detail.entryPlan.invalidations }}</p>
                <p><span>风险</span>{{ detail.risks.join('；') || '未取得' }}</p>
              </details>
            </div>
            <template #footer><n-space justify="end"><n-button size="small" secondary @click="addWatch(pick)">自选</n-button><n-button size="small" type="primary" @click="openKline(pick)">图表</n-button></n-space></template>
          </n-card>
        </section>
        <div v-else-if="!adaptivePicks.length" class="primary-empty" role="status"><p>{{ primaryEmptyMessage }}</p><p>研究观察已在本页独立展示，不用于补足主推荐。</p></div>
        <section v-if="hasDailyObservation" class="daily-observation-summary" aria-label="独立日线观察说明">
          <div class="adaptive-summary"><b>日线观察 · {{ dailyPicks.length }} 只 · 不计入主推荐</b></div>
          <p>日线条件仅供研究；市场环境、分钟结构、板块联动及资金证据未全部通过时，不进入正式主榜。</p>
          <p>{{ dailyAssessment.message || '本轮日线观察按已保存的价格与风险证据展示。' }}</p>
          <p>{{ dailyRankMeaning }}；排列顺序不代表上涨概率。</p>
        </section>
        <section v-if="dailyPicks.length" class="pick-grid daily-primary-grid" :aria-label="isDailyPrimary ? '日线条件推荐' : '日线观察'">
          <n-card v-for="(pick, index) in dailyPicks" :key="codeOf(pick)" size="small" :bordered="false" class="pick-card tier-adaptive daily-primary-card">
            <template #header><div class="pick-title"><b>{{ index + 1 }}</b><strong>{{ nameOf(pick) }}</strong><code>{{ codeOf(pick) }}</code><n-tag size="small" :bordered="false" type="info">{{ isDailyPrimary ? '日线条件' : '日线观察' }}</n-tag></div></template>
            <div class="pick-body">
              <p v-if="!isDailyPrimary" class="premarket-data-gap">{{ (pick.dataGaps || []).join('；') || '市场、板块或资金等正式准入证据仍待核验。' }}</p>
              <p class="daily-selection-reason">{{ pick.selectionReasons?.[0] || pick.reasons?.[0] || '查看本轮保存的日K与价格条件' }}</p>
              <div v-if="isDailyPrimary" class="first-reference"><span>首次日线推荐 {{ formatTime(firstRecommendationEvidence(pick).time) }}</span><b>{{ firstRecommendationEvidence(pick).price == null ? '首次参考价未记录' : `首次参考价 ¥${firstRecommendationEvidence(pick).price.toFixed(2)}` }}</b><span>{{ primaryRecommendationState(pick) }}</span></div>
              <div v-else class="first-reference"><span>本轮日线观察 {{ pick.decision_at ? formatTime(pick.decision_at) : '未记录' }}</span><b>{{ dailyValue(pick.referencePrice) === '未取得' ? '本轮参考价未记录' : `本轮参考价 ¥${dailyValue(pick.referencePrice)}` }}</b><span>{{ primaryRecommendationState(pick) }}</span></div>
              <div class="pick-quote"><strong>¥{{ dailyValue(pick.referencePrice) }}</strong><span>本轮参考价</span><span>{{ observationChange(pick.currentChange ?? pick.quote?.change_pct) }}</span></div>
              <div v-if="pick.quote" class="quote-evidence">{{ quoteEvidence(pick) }}</div>
              <p><span>日K基准</span>{{ pick.baselineAsOf || '未记录' }} · {{ pick.baselineSource || '来源未记录' }}</p>
              <div class="v11-facts daily-facts"><div><span>支撑 / 压力</span><b>¥{{ dailyValue(pick.support) }} / ¥{{ dailyValue(pick.resistance) }}</b></div><div><span>压力空间 / 风险距离</span><b>{{ dailyValue(pick.structureRewardRisk) }} 倍</b></div><div><span>MA5乖离 / ATR距离</span><b>{{ dailyValue(pick.biasMa5Pct) }}% / {{ dailyValue(pick.atrExtension) }} 倍</b></div><div><span>观察目标</span><b>下一交易日（T+1）</b></div></div>
              <details class="sk-help-details pick-details"><summary>查看日K证据、条件与风险缺口</summary>
                <p v-for="reason in pick.selectionReasons || pick.reasons || []" :key="reason"><span>{{ isDailyPrimary ? '入选依据' : '观察依据' }}</span>{{ reason }}</p>
                <p><span>当前档位</span>{{ pick.dailyProfileDecision?.[precisionProfile]?.label || precisionProfile }} · {{ isDailyPrimary ? '本轮通过已记录的日线价格和风险条件' : '仅记录日线条件，尚未通过正式准入' }}</p>
                <p v-if="pick.eventAssessment"><span>财务事件</span>财报 {{ pick.eventAssessment.coverage?.financials === true ? '已覆盖' : '待补' }} · 预告 {{ pick.eventAssessment.coverage?.forecast === true ? '已覆盖' : '待补' }} · 解禁 {{ pick.eventAssessment.coverage?.unlock === true ? '已覆盖' : '待补' }}</p>
                <p v-if="pick.eventAssessment"><span>14日解禁</span>{{ dailyValue(pick.eventAssessment.unlock14dPct) }}%</p>
                <p v-for="risk in pick.risks || pick.riskFlags || []" :key="risk"><span>风险</span>{{ risk }}</p>
                <p v-for="gap in pick.dataGaps || []" :key="gap"><span>证据缺口</span>{{ gap }}</p>
                <p v-if="pick.marketBreadth"><span>市场环境</span>{{ marketBreadthSummary(pick.marketBreadth) }}</p>
                <PickIndicatorEvidence :indicators="dailyIndicators(pick)" />
                <p><span>排序依据</span>{{ pick.rankMeaning || '本轮保存的成交金额与价格位置排序' }}</p>
                <p v-if="pick.dailyRankEvidence"><span>排序证据</span>开盘后涨幅 / ATR {{ dailyValue(pick.dailyRankEvidence.openReturnAtr) }} · 方向效率 {{ dailyValue(pick.dailyRankEvidence.directionalEfficiency) }} · 本档比较 {{ pick.dailyRankEvidence.referencePeerCount ?? '未记录' }} 只</p>
                <p><span>行情源时间</span>{{ pick.sourceTime || pick.quote?.provider_timestamp || pick.quote?.source_time || '未记录' }}</p>
                <p><span>条件生成</span>{{ formatTime(pick.decision_at) }}</p>
              </details>
            </div>
            <template #footer><n-space justify="end"><n-button size="small" secondary @click="addWatch(pick)">自选</n-button><n-button size="small" type="primary" @click="openKline(pick)">日K图表</n-button></n-space></template>
          </n-card>
        </section>
        <details v-if="insufficientCards.length && !isDailyPrimary" class="sk-help-details insufficient-evidence"><summary>未通过准入 · {{ insufficientCards.length }} 只</summary><p>查看数据缺口与风险原因。研究线索保留在独立观察区。</p><article v-for="{ pick, detail } in insufficientCards" :key="codeOf(pick)"><div><b>{{ nameOf(pick) }}</b><code>{{ codeOf(pick) }}</code><n-button size="tiny" secondary @click="showWhy(pick, true)">查看准入缺口</n-button></div><p>{{ primaryAdmissionReasons([...(pick.primaryAdmission?.missingReasons || []), ...(pick.primaryAdmission?.reasons || []), ...detail.risks]).join('；') || detail.reason }}</p></article></details>
      </n-spin>
      </template>
      <section v-if="invalidatedPicks.length" class="invalidated-recommendations"><h3>原推荐状态更新</h3><p>失效后退出主推荐；首次信号和原始依据继续保存在推荐记录。</p><article v-for="pick in invalidatedPicks" :key="codeOf(pick)"><b>{{ nameOf(pick) }} {{ codeOf(pick) }} · {{ primaryRecommendationState(pick) }}</b><p>首次主推荐 {{ formatTime(firstRecommendationEvidence(pick).time) }} · 参考价 {{ firstRecommendationEvidence(pick).price ?? '未记录' }}</p><p>{{ primaryAdmissionReasons([...(pick.primaryAdmission?.missingReasons || []), ...(pick.primaryAdmission?.reasons || [])]).join('；') || pick.transition || '查看原推荐与最新核验记录' }}</p></article></section>
      </details>
    </section>

    <PicksLedger v-for="mode in visitedLedgerModes" v-show="viewMode === mode" :key="mode" :mode="mode" :active="pageActive && viewMode === mode" :refresh-token="mode === 'records' ? recordsRefreshToken : 0" :records-view="recordsView" :display-run-id="recordsRunId" :display-as-of="adaptive.generatedAt || result.generatedAt || ''" :displayed-stocks="rankedPicks" :publication="publication" :review-filter="reviewFilter" @open-snapshot="openRecordSnapshot" @open-review="openStockReview" @open-chart="openKline" />

    <section v-show="viewMode === 'classic'">
      <n-tabs v-model:value="activeTier" type="segment" animated class="tier-tabs"><n-tab-pane v-for="tier in tierOptions" :key="tier.key" :name="tier.key"><template #tab><span class="tier-tab" :title="tier.note"><b>{{ tier.label }}</b></span></template></n-tab-pane></n-tabs>
      <details class="sk-help-details picks-method"><summary>方法与口径</summary><p>{{ tierData.description || (activeTier === 'regular' ? '均衡多因子与趋势质量策略。' : '暂无新版数据。') }}</p><p v-if="activeTier === 'aggressive'">“生成时未封板”只表示当时有成交、未停牌且低于涨停价至少0.01元，不保证之后可成交。卡片分数为候选百分位；触板概率仅在模型通过发布门槛时显示。</p></details>
      <n-tabs v-model:value="activeBoard" type="line" animated><n-tab-pane name="nonKeChuang" tab="非科创板" /><n-tab-pane name="kechuang" tab="科创板" /></n-tabs>
      <n-spin :show="loading">
        <section v-if="picks.length" class="pick-grid">
          <n-card v-for="(pick, index) in picks" :key="codeOf(pick)" size="small" :bordered="false" class="pick-card" :class="`tier-${activeTier}`">
            <template #header><div class="pick-title"><b>{{ index + 1 }}</b><strong>{{ nameOf(pick) }}</strong><code>{{ codeOf(pick) }}</code><n-tag size="small" :bordered="false" type="info">{{ scoreOf(pick) }} 分</n-tag></div></template>
            <div class="pick-body">
              <button class="pick-why" @click="showWhy(pick)"><span>{{ explainPick(pick).reason }}</span><b>为何入选 ↗</b></button>
              <p v-if="activeTier === 'aggressive'"><span>状态</span>{{ pick.buyability?.reason || '生成时未封板' }}<em v-if="permissionLabel(pick)"> · {{ permissionLabel(pick) }}</em></p>
              <p v-else><span>风险</span>{{ pick.riskDecision || pick.risk_decision || '已通过硬过滤' }}</p>
              <p v-if="degradedOf(pick).length"><span>降级</span>{{ degradedOf(pick).join('；') }}</p>
              <details class="sk-help-details pick-details"><summary>依据与模型</summary>
                <p><span>来源</span>{{ pick.screeningSource || pick.screening_source || pick.strategy || '策略筛选' }}</p>
                <p><span>评分</span>{{ pick.scoreMeaning || '当日同板块候选百分位' }} · {{ modelLabel(pick) }}</p>
                <p v-if="reasonsOf(pick).length"><span>依据</span>{{ reasonsOf(pick).join('；') }}</p>
                <template v-if="activeTier === 'conservative' && pick.modelStatus === 'qualified'"><p><span>收益下界</span>20日 {{ percent(pick.returnLowerBound20d) }} / 60日 {{ percent(pick.returnLowerBound60d) }}</p><p><span>预测风险</span>波动上界 {{ percent(pick.predictedVolatilityUpper20d) }} / 回撤Q10 {{ percent(pick.drawdownQuantile20d) }}</p></template>
                <template v-if="activeTier === 'regular' && pick.modelStatus === 'qualified'"><p><span>中性排名</span>5日 {{ Number(pick.excessRank5d || 0).toFixed(1) }} / 20日 {{ Number(pick.excessRank20d || 0).toFixed(1) }}</p><p><span>周期</span>{{ pick.expectedHoldingRange || '5–20d' }} · 行业中性</p></template>
                <p v-if="activeTier === 'aggressive'"><span>周期</span>未来1–3个交易日</p>
                <p v-if="activeTier === 'aggressive' && pick.modelStatus === 'qualified'"><span>触板概率</span>1日 {{ percent(pick.touchProbability1d) }} / 3日 {{ percent(pick.touchProbability3d) }} · 基准 {{ percent(pick.baseRate3d) }}</p>
              </details>
            </div>
            <template #footer><n-space justify="end"><n-button size="small" secondary @click="addWatch(pick)">自选</n-button><n-button size="small" type="primary" @click="openKline(pick)">图表</n-button></n-space></template>
          </n-card>
        </section>
        <n-empty v-else :description="shortfall ? `合格候选不足，缺额 ${shortfall} 只` : '暂无合格候选'" style="padding:56px 0" />
      </n-spin>
    </section>
    <n-drawer v-model:show="methodVisible" :width="500" placement="right"><n-drawer-content title="精选 · 方法与使用" closable><div class="pick-explanation">
      <template v-if="viewMode === 'adaptive' && !viewingHistory"><h3>本地精选</h3><p>09:25 核验集合竞价结果。盘中按所选打法评估，正式精选每轮最多五只。每只股票保留发布时的理由、价格和行情时间。高热度风向标可单独查看。</p><p>在推荐记录中可以查看原始名单、当轮规则及已到期样本的价格变化。</p></template>
      <template v-else>
      <ol class="usage-steps"><li><b>刷新扫描</b> · 检查列表生成时间、行情源时间和覆盖范围。</li><li><b>为何入选</b> · 查看实际因子、价格结构与失效条件。</li><li><b>图表</b> · 使用共用行情核对当前结构。</li><li><b>延后复盘</b> · 查看T+1、T+3、T+5的观察变化与模拟成交。</li></ol>
      <h3>机会精选 · 资金、持续趋势与入场位置</h3><p>全市场当日累计资金快照用于发现资金流向的板块和个股；随后核验同源30分钟资金净额、完整行业成分覆盖与持续价格结构，最后检查当前价格距结构低点的ATR距离。必需证据缺失时保留观察，不赋予 F-A 资格。每轮最多5只，不凑数；板块强度、个股强度、资金持续性、路径效率和入场距离的相对分位等权排序，展示原值、分位和权重。资金是供应商分类估算，排序不代表胜率或已成交收益。旧 E / M 名单保留原始版本，仅供历史复核。</p>
      <template v-if="isDailyPrimary"><h3>日线条件推荐</h3><p>使用上一完整交易日及更早的日K、当日新鲜报价、涨跌停状态、财报、业绩预告与解禁证据独立筛选。三档分别执行价格距离、压力空间和事件风险条件，每档最多5只；证据缺失或风险不满足仍可为空。日线条件以下一交易日（T+1）为观察目标，未经概率校准。</p><p>日线卡片展示原始日K指标、来源日期、支撑压力和风险缺口；分钟历史与上午模型的准备进度另列，日线条件不作为分钟模型已通过的证据。</p></template>
      <h3>分钟增强 · 任务化学习与规则研究</h3><p>分钟分支筛选沪深主板非ST，每档每轮最多5只。突破和修复使用启动分，延续使用主升分，再计入风险与市场状态调节。每轮重新核验队列，候选及未入选对照一同记录；已保存的V1.1记录仍显示其原版本公式。</p>
      <h3>主推荐与研究观察</h3><p v-if="!isDailyPrimary">主推荐只展示本轮通过统一准入的候选，数据缺失或风险条件未满足时允许空榜。正式主推荐按T+1合法退出的扣费净收益排序与准入。上午方向观察独立考察参考价到当日收盘的价格变化与回撤，不改变正式推荐排序，也不把当天上涨当作当天可卖出的盈利。</p><p>潜伏和延续是两类独立研究观察，在本地精选中直接显示，并随后台已完成的扫描更新；类别与目标日独立标注，不计入主推荐。研究规则分不是上涨概率。旧版候选保留原版本与原始证据，不标记为通过新准入。</p><p v-if="!isDailyPrimary">重复扫描继续使用账本记录的首次主推荐时间和参考价；没有记录的字段显示未知。后续失效的股票退出主推荐，原始记录继续保留，可在推荐记录中查看。</p>
      <details><summary>入选依据与指标</summary><p>量或价的同刻历史不足5日时不生成评分；5～19日仅供观察。正式候选须量价历史均达到20日、M/V/W/B关键因子有效且分钟证据新鲜，再通过本档风险门槛。数据覆盖不是胜率。缺失因子保持为空、得分贡献为零，固定权重不重新分配；缺失风险按该项上界计入惩罚。</p><p>事件、历史股性和换手参与规则分；市场情绪仅向下调节研究分；主推荐仍须独立通过市场、板块和资金准入，缺失时只保留研究记录。热门题材事件与真实报价用于观察名单；完整题材成分、资金与入场条件独立核验。研究分不是收益预测；未经校准的MFE、MAE及概率保持待校准。风险系数0.2等参数均为待验证初值，旧记录没有保存的证据不事后补写。</p></details>
      <details><summary>旧版历史分支名称</summary><div class="branch-list"><div v-for="(item,key) in PICK_BRANCHES" :key="key"><code>{{ key }}</code><span>{{ item.name }}</span></div></div></details>
      <h3>预测任务与复盘</h3><p>上午方向观察单独评估首次信号到当日收盘的表现与回撤，并保留T+1合法退出的扣费收益评估。下午入场任务继续考察下一交易日合法退出。潜伏、延续独立研究次日价格事件，不能用触板代替可成交盈利。各任务独立成熟、训练和验证。行情身份或价格路径存在冲突时隔离相关数据，旧模型不继续使用失效的数据版本。</p><p>模型使用时间顺序的训练、校准、滚动检验与最终留出。未完成验证时保留规则研究状态，不显示预测概率；启用模型后必须满足预期净收益和风险调整效用均为正，允许本轮零只。</p>
      <h3>策略分组</h3><p>V1.2三档共用研究排序，分别执行乖离、ATR、结构盈亏比、业绩与解禁门槛。事件风险覆盖未知时仅观察；已知负面业绩预告或超限解禁独立否决。激进档在分钟突破已核验时允许上方压力与盈亏比未知，但不生成目标价；已知盈亏比仍须达标。旧版不同策略的分值不能直接比较，旧契约模型不会用于新规则。</p>
      <details><summary>定时扫描与学习</summary><p>交易日按北京时间 09:25 核验集合竞价，09:40、09:55、10:30、14:55 运行盘中扫描，15:30 归档与复盘。每周五 15:45 运行本地训练。自动推荐和自动学习分别控制。错过时点保留遗漏记录，手动刷新不计入正式训练。</p><p>默认至少120个成熟交易日、1000条有效样本，并满足训练和校准分段要求后才检验模型。独立留出段至少60个信号日、50笔完成交易；训练与验证按实际标签结束时间隔离，至少留5个交易日间隔。扣费收益与相对优势的置信下界须为正，回撤不恶化，再从模型实际创建后开展至少20个交易日且至少50笔完成观察的前瞻影子验证。失败标签日与空仓日保留，未达要求继续使用规则。</p><p>本地精选读取后台最新完成并保存的扫描，页面可见时每30秒自动同步，返回页面时重新读取。主推荐、日线观察、潜伏与延续观察随同一快照更新。“刷新扫描”成功后以新结果覆盖当前列表，失败时保留已保存的结果；新一轮无合格候选时明确显示空结果。查看扫描历史时保留所选快照，点击“返回当前”恢复最新结果。模拟成交使用下一完整分钟入场，满足T+1后尝试期限收盘退出；遇跌停、停牌或容量不足则继续持仓，逐日标价并等待首个有完整证据的可卖分钟。缺路径不跳过，未成交独立记录；价格观察与模拟收益均不是用户真实交易。</p></details>
      </template>
    </div></n-drawer-content></n-drawer>
    <n-drawer v-model:show="explanationVisible" :width="520" placement="right"><n-drawer-content :title="`${nameOf(selectedPick)} · ${selectedIsInsufficient ? '交易条件未满足' : '为什么入选'}`" closable><div class="pick-explanation">
      <h3>{{ explanation.title }}</h3><small>快照 {{ formatTime(adaptive.generatedAt || result.generatedAt) }} · 行情来源 {{ selectedEvidenceSummary && explanation.source === '未取得' ? '摘要未提供来源字段' : explanation.source }}<br/>推荐逻辑 {{ selectedEvidenceSummary && explanation.logicVersion === '旧记录未保存' ? '摘要未提供逻辑版本' : explanation.logicVersion }}</small>
      <p v-if="selectedEvidenceSummary" class="legacy-notice">当前为准入摘要。指标明细、研究分与来源附件未在此展开，完整证据保留在原始扫描记录中。</p>
      <h3>{{ selectedIsInsufficient ? '已记录线索（非交易候选）' : '为什么入选' }}</h3><ul v-if="explanation.reasons.length" class="explanation-reasons"><li v-for="reason in explanation.reasons" :key="reason">{{ reason }}</li></ul><p v-else>{{ selectedEvidenceSummary ? '摘要未列出具体线索，请查看原始扫描记录。' : explanation.reason }}</p>
      <p v-if="explanation.legacyNotice && !selectedEvidenceSummary" class="legacy-notice">{{ explanation.legacyNotice }}</p>
      <details v-if="explanation.savedExplanation"><summary>原记录说明（不作为补写的入选依据）</summary><p>{{ explanation.savedExplanation }}</p></details>
      <h3>风险与反证</h3><ul v-if="explanation.risks.length" class="explanation-reasons"><li v-for="risk in explanation.risks" :key="risk">{{ risk }}</li></ul><p v-else>未取得具体风险说明，需进一步核验。</p>
      <section v-if="explanation.evidenceChecks.length" class="evidence-checks">
        <h3>入选条件核验</h3>
        <p v-for="check in explanation.evidenceChecks" :key="check.key">{{ check.passed ? '✓' : '—' }} {{ check.label }}：{{ check.passed ? '满足' : '未满足' }}</p>
        <p>同刻历史样本：{{ explanation.baselineDays ?? 0 }}/20 个交易日；来源：{{ explanation.baselineSource }}</p>
        <p v-if="explanation.missingHistoryDates.length">待补齐日期：{{ explanation.missingHistoryDates.join('、') }}</p>
        <p>{{ isV11Pick(selectedPick) ? '缺失可选因子保留为空，不重新分配权重；报价与交易状态仍须通过检查。' : '此处保留历史快照当时的核验口径。' }}资金指标为供应商分类估算。</p>
      </section>
      <h3>推荐指标 · 当时的数值与判断</h3><p v-if="selectedEvidenceSummary && !Array.isArray(selectedPick.indicatorEvidence)">指标明细未随本页摘要加载，请查看原始扫描记录。</p><PickIndicatorEvidence v-else :indicators="explanation.indicators" />
      <details v-if="!selectedEvidenceSummary"><summary>{{ explanation.scoreLabel }} · {{ scoreOf(selectedPick) }}（不是胜率）</summary><p>{{ explanation.scoreMeaning }}</p><p>{{ explanation.formula }}</p><div v-for="row in explanation.modelScores" :key="row.key" class="score-row"><span>{{ row.key }} · {{ row.label }}</span><b>{{ row.value }}</b></div></details>
      <h3>证据与来源</h3><p v-if="selectedEvidenceSummary && !Array.isArray(selectedPick.evidence)">来源附件未随本页摘要加载，请查看原始扫描记录。</p><p v-else-if="!explanation.evidence.length">该快照未保留来源；刷新全部后再核对。</p><article v-for="(item,index) in explanation.evidence" :key="index" class="evidence-item"><b>{{ item.title || item.type || '来源' }}</b><p>{{ item.summary || '无摘要' }}</p><small>提取于 {{ formatTime(item.fetched_at) }}（非原始发布时间）</small><a v-if="item.url" :href="item.url" target="_blank" rel="noopener noreferrer">查看来源 ↗</a></article>
      <h3>触发与退出条件</h3><p>观察周期：{{ explanation.entryPlan.holdingWindow }}</p><p>触发：{{ explanation.entryPlan.trigger }}</p><p>失效：{{ explanation.entryPlan.invalidations }}</p><p>不追：{{ explanation.entryPlan.noChase }}</p>
      <details><summary>数据缺口</summary><p>{{ (explanation.quality.gaps || []).join('；') || (selectedEvidenceSummary ? '摘要未列出数据缺口检查' : '旧记录未保存数据缺口检查') }}</p><p>60日历史：{{ explanation.quality.history60d === true ? '有' : '不足 / 未取得' }}；尾盘分钟数据：{{ explanation.quality.minuteTail === true ? '有' : '未取得' }}。文本摘要需回原文核验。</p></details>
      <n-space style="margin-top:18px"><n-button type="primary" @click="openKline(selectedPick)">图表</n-button></n-space>
    </div></n-drawer-content></n-drawer>
    <n-drawer v-model:show="historyVisible" :width="520" placement="right"><n-drawer-content title="精选历史" closable><n-spin :show="historyLoading">
      <div v-if="historyItems.length" class="history-list">
        <article v-for="item in historyItems" :key="item.run_id" class="history-run">
          <div class="history-head"><div><b>{{ formatTime(historyResult(item).generatedAt || item.as_of) }}</b><small>{{ historySlotLabel(item) }}<template v-if="!isReviewHistory(item)"><template v-if="historyResult(item).opportunityChannels"> · 机会精选 {{ historyOpportunities(item).length }} 只 · 模型验证精选 {{ historyCandidates(item).length }} 只</template><template v-else-if="historyResult(item).premarketAssessment"> · 集合竞价 / 开盘预案 {{ historyPremarketCandidates(item).length }} 只</template><template v-else-if="isDailyPrimaryRun(historyResult(item))"> · 日线条件推荐 {{ historyCandidates(item).length }} 只</template><template v-else-if="hasNextDayHistory(item)"> · {{ historySavedSummary(item).splitQueues ? '潜伏' : '次日观察' }} {{ historyNextDayCandidates(item).length }} 只 · 交易候选 {{ historyCandidates(item).length }} 只<template v-if="historySavedSummary(item).splitQueues"> · 延续 {{ historyContinuationCandidates(item).length }} 只</template></template><template v-else> · {{ historyCandidates(item).length }} 只</template></template> · {{ historyStatusLabel(item) }}</small></div><n-button v-if="isScanHistory(item)" size="small" secondary @click="restoreHistory(item)">查看</n-button></div>
          <details v-if="isReviewHistory(item)" class="sk-help-details history-review">
            <summary>查看{{ item.mode === 'king_review' ? '复盘' : '学习' }}摘要</summary>
            <p>{{ reviewSummary(item) }}</p>
            <p v-if="historyResult(item).review">核查 {{ historyResult(item).review.runCount ?? '未知' }} 次运行 · {{ historyResult(item).review.weightsChanged === false ? '未调整权重' : '以本轮学习记录为准' }}</p>
            <p v-if="historyResult(item).localTraining?.status">训练状态：{{ historyResult(item).localTraining.status }}</p>
            <template v-if="historyResult(item).observationReview?.observations?.length">
              <p>观察 {{ historyResult(item).observationReview.observation_count ?? '—' }} 条 · 可核验 {{ historyResult(item).observationReview.verified_count ?? '—' }} 条 · 未知 {{ historyResult(item).observationReview.unknown_count ?? '—' }} 条。价格变化用于复盘，不是成交收益。</p>
              <table class="observation-table"><thead><tr><th>候选</th><th>当时报价</th><th>复盘报价</th><th>变化</th></tr></thead><tbody>
                <tr v-for="(observation, index) in historyResult(item).observationReview.observations" :key="`${observation.run_id}-${observation.code}-${index}`">
                  <td :title="`${observation.code} · ${observation.decision_at || '生成时间未知'}`">{{ observation.name || observation.code }}</td>
                  <td :title="`${quoteSourceLabel(observation.baseline_quote?.source)} · ${observation.baseline_quote?.source_time || '源时间未知'}`">{{ observationPrice(observation.baseline_quote?.price) }}</td>
                  <td :title="`${quoteSourceLabel(observation.review_quote?.source)} · ${observation.review_quote?.source_time || '源时间未知'}`">{{ observationPrice(observation.review_quote?.price) }}</td>
                  <td :title="(observation.gaps || []).join('；')">{{ observationChange(observation.observation_change_pct) }}</td>
                </tr>
              </tbody></table>
            </template>
          </details>
          <div v-else-if="historyOpportunities(item).length || historyPremarketCandidates(item).length || historyCandidates(item).length || historyNextDayCandidates(item).length || historyContinuationCandidates(item).length">
            <template v-if="historyOpportunities(item).length"><p class="history-channel">机会精选 · {{ historyOpportunities(item).length }} 只 · 保存时研究等级</p><div class="history-candidates"><n-tag v-for="(pick, index) in historyOpportunities(item)" :key="`${item.run_id}-opportunity-${codeOf(pick)}-${index}`" size="small" type="info" :bordered="false">#{{ index + 1 }} {{ nameOf(pick) }} · {{ pick.opportunity?.grade || '未分级' }}</n-tag></div></template>
            <template v-if="historyPremarketCandidates(item).length"><p class="history-channel">集合竞价 / 开盘条件预案 · {{ historyPremarketCandidates(item).length }} 只 · 昨夜基准 {{ historyResult(item).premarketAssessment?.baselineSession || historyResult(item).premarketAssessment?.baselineAsOf || '未记录' }}</p><div class="history-candidates"><n-tag v-for="(pick, index) in historyPremarketCandidates(item)" :key="`${item.run_id}-premarket-${codeOf(pick)}-${index}`" size="small" type="info" :bordered="false">#{{ index + 1 }} {{ nameOf(pick) }} · 历史条件预案</n-tag></div></template>
            <template v-if="historyNextDayCandidates(item).length"><p class="history-channel">{{ historySavedSummary(item).splitQueues ? '未触板潜伏' : '历史次日观察（未分队列）' }} · 分数用于研究排序，不是涨停概率</p><div class="history-candidates"><n-tag v-for="(pick, index) in historyNextDayCandidates(item)" :key="`${item.run_id}-next-day-${codeOf(pick)}-${index}`" size="small" type="warning" :bordered="false">#{{ pick.rank ?? index + 1 }} {{ nameOf(pick) }} · 观察分 {{ nextDayScore(pick) }} · 目标 {{ pick.nextDaySignal?.targetSession || '下一交易日' }}</n-tag></div></template>
            <template v-if="historyCandidates(item).length"><p v-if="hasNextDayHistory(item) || isDailyPrimaryRun(historyResult(item))" class="history-channel">{{ isDailyPrimaryRun(historyResult(item)) ? '日线条件推荐 · T+1' : '交易条件候选' }}</p><div class="history-candidates"><n-tag v-for="(pick, index) in historyCandidates(item)" :key="`${item.run_id}-entry-${codeOf(pick)}-${index}`" size="small" :bordered="false">#{{ pick.rank ?? index + 1 }} {{ nameOf(pick) }}<template v-if="!isDailyPrimaryRun(historyResult(item))"> · {{ pick.modelBranch || pick.model }} · {{ scoreOf(pick) }}</template><template v-else> · 日K {{ pick.baselineAsOf || '日期未记录' }}</template></n-tag></div></template>
            <details v-if="historyContinuationCandidates(item).length" class="sk-help-details"><summary>已触板延续 · {{ historyContinuationCandidates(item).length }} 只辅助观察</summary><div class="history-candidates"><n-tag v-for="(pick, index) in historyContinuationCandidates(item)" :key="`${item.run_id}-continuation-${codeOf(pick)}-${index}`" size="small" :bordered="false">#{{ pick.rank ?? index + 1 }} {{ nameOf(pick) }} · 延续分 {{ nextDayScore(pick) }} · 目标 {{ pick.nextDaySignal?.targetSession || '下一交易日' }}</n-tag></div></details>
          </div><n-empty v-else size="small" :description="historyEmptyLabel(item)" />
        </article>
      </div><n-empty v-else description="暂无历史" />
    </n-spin></n-drawer-content></n-drawer>
  </main>
</template>

<style scoped>
.pick-rank { font-weight: 600; color: var(--sk-text-muted); font-size: 13px; }
.shortlist-empty { padding: 20px 0 8px; }
.shortlist-empty p, .custom-screen p, .custom-results small { color: var(--sk-text-muted); }
.custom-screen { display: grid; gap: 8px; }
.strategy-picker{display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--sk-text-muted)}.strategy-picker select{padding:7px;border:1px solid var(--sk-border);border-radius:6px;background:var(--sk-surface);color:var(--sk-text)}.strategy-channels{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin:12px 0}.strategy-channels article,.stock-strategies section{padding:10px;border:1px solid var(--sk-border);border-radius:6px}.strategy-channels span{margin-left:10px}.strategy-channels p{margin:5px 0;color:var(--sk-text-muted)}.stock-strategies{display:flex;flex-direction:column;gap:8px;margin:10px 0}.strategy-import{display:grid;gap:10px;margin-bottom:22px;padding-bottom:20px;border-bottom:1px solid var(--sk-border)}.strategy-import h3,.strategy-import p{margin:2px 0}.custom-rule-list{display:flex;gap:8px;flex-wrap:wrap}.custom-rule-list>p{flex-basis:100%}.rule-preview article{padding:8px 0;border-bottom:1px solid var(--sk-border)}
.custom-screen button { justify-self: start; }
.custom-screen p, .custom-results p { margin: 4px 0 8px; }
.custom-results { display: grid; gap: 8px; max-height: 46vh; overflow-y: auto; }
.custom-pagination { display: flex; align-items: center; justify-content: space-between; }

.picks-controls{margin:6px 0 14px;font-size:12px;color:var(--sk-text-muted)}
.picks-control-actions{display:flex;align-items:center;flex-wrap:wrap;gap:10px;padding:14px 0 5px}
.picks-more-details{margin:22px 0;border-top:1px solid var(--sk-border);padding:16px 0;font-size:13px}
.picks-more-details>summary{font-weight:600;color:var(--sk-text-muted);padding:4px 0}
.focus-stocks{margin:18px 0 20px;padding:18px;border:1px solid var(--sk-border);border-radius:12px;background:var(--sk-surface)}
.focus-list{margin-top:14px}
.focus-stock{padding:15px 0;border-top:1px solid var(--sk-border)}
.focus-stock:first-child{border-top:0;padding-top:4px}
.focus-stock-heading,.focus-stock-heading>div{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.focus-stock-heading{justify-content:space-between}
.focus-stock-heading strong{font-size:16px}
.focus-stock-heading code,.focus-theme{font-size:12px;color:var(--sk-text-muted)}
.focus-theme{padding:3px 7px;border-radius:4px;background:var(--sk-surface-2)}
.focus-stock-body{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:14px;align-items:center;margin-top:10px}
.focus-stock-body p,.focus-stock details{font-size:12px;line-height:1.7;margin:6px 0}
.focus-price{display:flex;gap:12px;align-items:baseline;font-variant-numeric:tabular-nums}
.focus-price strong{font-size:20px}.focus-price span{font-size:13px}
.focus-pending{color:var(--sk-text-muted)}.focus-actions{display:flex;gap:8px}
.mainline-catalyst{line-height:1.8!important}
@media(max-width:650px){.focus-stocks{padding:14px}.focus-stock-body{grid-template-columns:1fr}.focus-actions{justify-content:flex-end}.focus-stock-heading{align-items:flex-start}}
.theme-board,.theme-feedback{margin:14px 0 20px;padding:18px;border:1px solid var(--sk-border);border-radius:12px;background:var(--sk-surface)}.theme-board{border-top:3px solid var(--sk-accent)}.theme-section-heading{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}.theme-section-heading h3{font-size:17px;margin:0 0 7px}.theme-section-heading p,.theme-source{font-size:12px;line-height:1.7;color:var(--sk-text-muted);margin:6px 0}.theme-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(270px,100%),1fr));gap:12px;margin:14px 0}.theme-card{padding:14px;border:1px solid var(--sk-border);border-radius:9px;background:var(--sk-surface-2);min-width:0}.theme-card.theme-selected{border-color:var(--sk-accent)}.theme-card-heading{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}.theme-card-heading>strong{font-size:14px}.theme-card-heading>span{font-size:12px;color:var(--sk-text-muted)}.theme-metrics{display:grid;grid-template-columns:1fr 1fr;gap:12px 9px;margin:16px 0}.theme-metrics dt{color:var(--sk-text-muted);font-size:11px;line-height:1.5}.theme-metrics dd{font-size:15px;margin:4px 0 0;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.theme-card p,.theme-card details,.theme-missed,.theme-feedback-summary{font-size:12px;line-height:1.7}.theme-card p{margin:8px 0}.theme-card details{margin-top:12px}.theme-feedback-adjustment{font-size:12px;color:var(--sk-accent);line-height:1.7}.theme-gap,.theme-empty{font-size:12px;line-height:1.7;border-left:2px solid #d39b36;padding:6px 10px;margin:10px 0;color:var(--sk-text-muted)}.theme-table-wrap{overflow-x:auto;margin:12px 0}.theme-review-table{width:100%;border-collapse:collapse;font-size:12px;line-height:1.6}.theme-review-table th,.theme-review-table td{padding:8px;text-align:left;border-bottom:1px solid var(--sk-border)}.theme-review-table th{font-weight:500;color:var(--sk-text-muted)}.theme-review-table code{font-size:11px;color:var(--sk-text-muted)}.pick-body .theme-stock-identity{padding:8px 10px;background:var(--sk-surface-2);border-radius:5px;font-size:12px;line-height:1.7}@media(max-width:650px){.theme-section-heading{flex-direction:column}.theme-board,.theme-feedback{padding:14px}}
.opportunity-section{margin:18px 0 22px;padding:16px;border:1px solid var(--sk-accent);border-radius:12px;background:color-mix(in srgb,var(--sk-surface-2) 35%,transparent)}.opportunity-section>.adaptive-summary{margin-top:0}.opportunity-intro{font-size:13px;line-height:1.7;margin:8px 0 14px;color:var(--sk-text-muted)}.opportunity-card{border-top:3px solid var(--sk-accent)!important}.opportunity-historical{border-top-color:var(--sk-border)!important}.opportunity-grid{grid-template-columns:repeat(auto-fit,minmax(min(340px,100%),1fr))}.opportunity-footnote{font-size:11px;line-height:1.7;color:var(--sk-text-muted);margin:14px 0 0}.opportunity-observations{margin-top:14px;font-size:12px;line-height:1.7}.opportunity-observations article{padding:10px 0;border-top:1px solid var(--sk-border)}.opportunity-observations article p{margin:5px 0;color:var(--sk-text-muted)}
.primary-readiness{margin:14px 0;padding:14px;border:1px solid var(--sk-border);border-left:3px solid #d39b36;border-radius:10px;background:var(--sk-surface);font-size:13px;line-height:1.7}.primary-readiness p{margin:7px 0;color:var(--sk-text-muted)}
.admission-diagnostics{margin:14px 0;padding:14px;border:1px solid var(--sk-border);border-radius:10px;background:var(--sk-surface);font-size:12px;line-height:1.65}.admission-diagnostics>summary{font-size:14px;font-weight:600;cursor:pointer}.admission-diagnostics[open]>summary{margin-bottom:10px}.admission-check-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}.admission-check{display:flex;flex-direction:column;gap:4px;padding:10px;background:var(--sk-surface-2);border-radius:6px;border-left:3px solid #18a058}.admission-check.check-blocked{border-left-color:#d39b36}.admission-check small,.admission-diagnostics>small{color:var(--sk-text-muted)}.admission-check b{font-variant-numeric:tabular-nums}.pick-body .daily-selection-reason{display:block;font-size:13px}.daily-facts{margin:10px 0}
.premarket-plans{margin-bottom:22px;padding:16px;border:1px solid var(--sk-accent);border-radius:12px;background:color-mix(in srgb,var(--sk-surface-2) 45%,transparent)}.premarket-historical{border-color:var(--sk-border);background:var(--sk-surface-2)}.premarket-summary{margin-top:0}.premarket-notice{font-size:13px;line-height:1.7;margin:8px 0 14px}.premarket-historical .premarket-notice{font-weight:600}.premarket-data-gap{padding:10px 12px;border-left:3px solid #d39b36;background:var(--sk-surface);font-size:12px;line-height:1.7;margin:10px 0 16px}.premarket-card{border-top:3px solid var(--sk-accent)!important}.premarket-historical .premarket-card{border-top-color:var(--sk-border)!important}.pick-body>p.premarket-reason{display:block;line-height:1.7;margin:0 0 10px}.premarket-levels{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:10px;background:var(--sk-surface-2);border-radius:6px;margin:10px 0;font-size:12px}.premarket-levels>div{display:flex;justify-content:space-between;gap:8px}.premarket-levels b{font-variant-numeric:tabular-nums}.premarket-footnote{font-size:11px;color:var(--sk-text-muted);line-height:1.6;margin:14px 0 0}.premarket-plans .pick-grid{grid-template-columns:repeat(auto-fit,minmax(min(340px,100%),1fr))}
.picks-loading{display:flex;align-items:center;justify-content:center;gap:12px;min-height:180px;color:var(--sk-text-muted)}
.pick-body>p.next-day-reason,.pick-body>p.quote-coverage{display:block}
.history-channel{margin:10px 0 6px;font-size:11px;color:var(--sk-text-muted)}
.refresh-progress{margin:12px 0;padding:12px;background:var(--sk-surface-2);border-radius:8px;font-size:12px}.refresh-progress>div{display:flex;justify-content:space-between;gap:14px;margin-bottom:8px}.refresh-progress span,.refresh-progress small{color:var(--sk-text-muted)}.refresh-progress small{display:block;margin-top:7px}.adaptive-summary>div{flex-wrap:wrap}
.v11-facts{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:4px 0 12px;padding:10px;background:var(--sk-surface-2);border-radius:6px;font-size:11px}.v11-facts>div{display:flex;flex-direction:column;gap:3px}.v11-facts b{font-weight:500;font-variant-numeric:tabular-nums}.background-switch{white-space:nowrap}
.indicator-highlights{display:flex;flex-wrap:wrap;gap:5px 12px;margin:0 0 8px;font-size:10px;color:var(--sk-text-muted)}.indicator-highlights b{color:var(--sk-text);font-variant-numeric:tabular-nums}.explanation-reasons{padding-left:18px}.explanation-reasons li{margin:7px 0}.legacy-notice{padding:9px 11px;border-left:3px solid var(--sk-accent);background:var(--sk-surface-2)}.insufficient-evidence{margin:18px 0;font-size:12px}.insufficient-evidence>article{padding:10px 0;border-top:1px solid var(--sk-border)}.insufficient-evidence>article>div{display:flex;align-items:center;gap:10px}.insufficient-evidence code{color:var(--sk-text-muted)}.insufficient-evidence .n-button{margin-left:auto}
.quote-coverage{display:flex;flex-wrap:wrap;gap:5px 18px;margin:-4px 0 12px;color:var(--sk-text-muted);font-size:11px;line-height:1.6}.quote-evidence{margin:-4px 0 10px;color:var(--sk-text-muted);font-size:10px;line-height:1.6;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.history-review{margin-top:10px;font-size:11px;line-height:1.6}.observation-table{width:100%;border-collapse:collapse;font-size:10px;font-variant-numeric:tabular-nums}.observation-table th,.observation-table td{padding:5px 3px;text-align:right;border-bottom:1px solid var(--sk-border)}.observation-table th:first-child,.observation-table td:first-child{text-align:left}.observation-table th{color:var(--sk-text-muted);font-weight:500}
.pick-why{display:flex;flex-direction:column;gap:5px;width:100%;padding:0 0 10px;text-align:left;background:none;border:0;cursor:pointer;font:inherit;font-size:11px;line-height:1.6}.pick-why span{color:var(--sk-text)}.pick-why b{font-size:10px;color:var(--sk-accent);font-weight:500}.pick-explanation{font-size:12px;line-height:1.8;color:var(--sk-text)}.pick-explanation h3{font-size:14px;margin:18px 0 8px}.pick-explanation small{color:var(--sk-text-muted);font-size:10px}.pick-explanation details{margin:16px 0;padding-top:10px;border-top:1px solid var(--sk-border)}.pick-explanation summary{cursor:pointer;color:var(--sk-accent)}.usage-steps{padding-left:20px}.usage-steps li{margin:8px 0}.branch-list,.fact-grid{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin:14px 0}.branch-list>div,.fact-grid>div{padding:8px;background:var(--sk-surface-2);border-radius:5px}.branch-list code{color:var(--sk-accent);margin-right:12px}.fact-grid span{display:block;color:var(--sk-text-muted);font-size:10px}.score-row{display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid var(--sk-border)}.evidence-item{margin:12px 0;padding:10px;background:var(--sk-surface-2);border-radius:6px;overflow-wrap:anywhere}.evidence-item p{margin:6px 0}.evidence-item a{display:block;color:var(--sk-accent)}

.picks-page{min-height:100%;box-sizing:border-box;padding:26px 28px 24px;background:var(--sk-page-bg);color:var(--sk-text)}.picks-page header{display:flex;align-items:center;gap:10px;margin-bottom:14px}.picks-page header>div:first-child{margin-right:auto}.picks-page h2{margin:0 0 4px;font-size:24px}.picks-page header p{margin:0;color:var(--sk-text-muted)}.background-switch{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--sk-text-muted)}.background-state{margin:-4px 0 6px;font-size:11px;color:var(--sk-text-muted)}.sync-alert{margin-bottom:10px}.meta-row{display:flex;flex-wrap:wrap;gap:22px;padding:12px 2px;color:var(--sk-text-muted);font-size:12px}.view-tabs{margin-bottom:10px}.adaptive-summary{display:flex;align-items:center;justify-content:space-between;gap:16px;margin:8px 0 12px;padding:12px;border-left:3px solid var(--sk-accent);background:color-mix(in srgb,var(--sk-surface) 82%,transparent)}.adaptive-summary div{display:flex;flex-direction:column;gap:3px}.adaptive-summary small,.adaptive-summary span{color:var(--sk-text-muted)}.tier-tabs{margin-top:4px}.tier-tab{display:flex;align-items:baseline;gap:8px}.tier-tab small{opacity:.65;font-size:11px}.tier-intro{margin:2px 0 4px;padding:10px 12px;border-left:3px solid var(--sk-accent);border-radius:4px;background:color-mix(in srgb,var(--sk-surface) 82%,transparent);color:var(--sk-text-muted);font-size:12px}.aggressive-note{margin-bottom:12px}.pick-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(350px,1fr));gap:12px}.pick-card{background:var(--sk-surface)!important;border:1px solid var(--sk-border)!important}.pick-card.tier-adaptive{border-top:3px solid var(--sk-accent)!important}.pick-card.tier-conservative{border-top:3px solid #18a058!important}.pick-card.tier-regular{border-top:3px solid #2080f0!important}.pick-card.tier-aggressive{border-top:3px solid #d03050!important}.pick-title{display:grid;grid-template-columns:24px 1fr auto auto;align-items:center;gap:8px}.pick-title>b{color:var(--sk-accent)}.pick-title code{font-size:11px;color:var(--sk-text-muted)}.pick-body p{display:grid;grid-template-columns:76px 1fr;gap:8px;margin:7px 0;font-size:12px;line-height:1.58}.pick-body span{color:var(--sk-text-muted)}.pick-body em{color:#d03050;font-style:normal}.history-list{display:flex;flex-direction:column;gap:12px}.history-run{padding:12px;border:1px solid var(--sk-border);border-radius:8px;background:var(--sk-surface)}.history-head{display:flex;align-items:center;justify-content:space-between;gap:12px}.history-head>div{display:flex;flex-direction:column;gap:3px}.history-head small{color:var(--sk-text-muted)}.history-candidates{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}@media(max-width:850px){.picks-page{padding:16px 14px 24px}.picks-page header{align-items:stretch;flex-direction:column}.picks-page header>div:first-child{margin-right:0}.tier-tab small{display:none}.pick-grid{grid-template-columns:1fr}.pick-title{grid-template-columns:22px 1fr auto}.pick-title code{grid-column:2}.pick-title .n-tag{grid-row:1 / span 2;grid-column:3}.meta-row{gap:8px 16px}.adaptive-summary{align-items:flex-start;flex-direction:column}}
.picks-eyebrow{font-size:10px;letter-spacing:2px;font-weight:700;color:var(--sk-accent);margin-bottom:8px}.picks-page h2{letter-spacing:-.8px}.pick-card{border-radius:12px}.adaptive-summary{border-radius:8px}
.picks-page>header{gap:10px}.picks-page>header>h2{margin:0 auto 0 0;font-size:24px}.picks-meta{display:flex;align-items:flex-start;justify-content:space-between;gap:15px;color:var(--sk-text-muted);font-size:11px;margin:12px 0}.picks-meta details{text-align:right}.picks-method{margin:8px 0 16px}.pick-quote{display:flex;align-items:baseline;gap:13px;padding:5px 0 10px;font-variant-numeric:tabular-nums}.pick-quote strong{font-size:25px;font-weight:550}.pick-quote>span{font-size:13px}.pick-quote .up{color:var(--sk-up)}.pick-quote .down{color:var(--sk-down)}.pick-risk{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.pick-details{padding-top:8px;border-top:1px solid var(--sk-border)}.pick-body .pick-details p{font-size:11px}.adaptive-summary>div{flex-direction:row;align-items:center;gap:12px}
.recommendation-objectives{padding:12px 16px;border:1px solid var(--sk-border);border-radius:8px;margin:10px 0;color:var(--sk-text-muted);font-size:12px;line-height:1.6}.recommendation-objectives p{margin:4px 0}.primary-empty{padding:28px 16px;text-align:center;border:1px dashed var(--sk-border);border-radius:8px;margin:14px 0;color:var(--sk-text-muted)}.first-reference{display:flex;flex-wrap:wrap;gap:8px 14px;padding:8px 0;color:var(--sk-text-muted);font-size:12px}.research-observations{margin-top:22px;padding:14px;border:1px solid var(--sk-border);border-radius:8px}.research-observations>h3{margin:0 0 14px;font-size:14px;font-weight:600;line-height:1.6}.research-observations>.next-day-watch+.next-day-watch{margin-top:20px}.invalidated-recommendations{margin:16px 0;font-size:12px;color:var(--sk-text-muted)}.invalidated-recommendations article{padding:10px;border-top:1px solid var(--sk-border)}
</style>
