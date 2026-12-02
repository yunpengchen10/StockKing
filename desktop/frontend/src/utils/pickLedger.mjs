const present = value => value !== null && value !== undefined && value !== ''

export function channelAssessment(channel) {
  const d = channel.diagnostics
  if (!d) return channel.reason || (channel.count === 0 ? '此轮未记录分项评估。' : '')
  const parts = [
    ['候选', d.candidateCount], ['公共准入未通过', d.eligibilityRejectedCount],
    ['证据不足', d.missingEvidenceCount], ['已评估但条件未满足', d.patternRejectedCount],
    ['规则命中', d.matchedCount],
  ]
  if (d.unclassifiedCount > 0) parts.push(['未分类', d.unclassifiedCount])
  const summary = parts.filter(([, count]) => Number.isInteger(count))
    .map(([label, count]) => `${label} ${count} 只`).join(' · ')
  return summary || channel.reason || ''
}

export function channelWindowNote(channel, round, formatTime) {
  const d = channel.diagnostics
  if (d?.windowReady !== false || !d.earliestEligibleAt) return ''
  const earliest = '分钟窗口最早可评估时间 ' + formatTime(d.earliestEligibleAt)
  return round?.official === true && ['0920', '0925', '0940'].includes(round.scanSlot)
    ? earliest + '。按计划首个完整窗口为 09:55。' : earliest
}
export const LEDGER_STATUS = {
  pending: '待复盘', pending_review: '待复盘', not_due: '尚未到期', due: '已到期，待执行',
  review_not_run: '已到期，尚未执行', calendar_unavailable: '交易日历待核验',
  mature_price_pattern: '价格模式已观察', observation_only: '仅观察记录',
  daily_observation_only: '日线记录，尚未作独立效果验证',
  opportunity_research_only: '机会研究记录 · 未验证成交收益',
  missing_data: '待补齐', pending_data: '待补齐', incomplete: '待补齐',
  complete: '已复盘', completed: '已复盘', reviewed: '已复盘', mature: '已复盘',
  filled: '模拟已成交', unfilled: '未成交', not_filled: '未成交',
  no_fill: '未成交', unavailable_at_signal: '信号时不可成交',
  not_filled_within_five_minutes: '入场窗口未成交', simulated_fill: '模拟已成交',
  exit_blocked: '模拟退出受阻', simulated_entry_exit_blocked: '已模拟入场，退出受阻',
  unverified: '证据不足', insufficient: '证据不足', rules_cold_start: '人工规则 · 积累样本',
  collecting: '积累样本', accumulating: '积累样本', insufficient_samples: '积累样本',
  training: '训练中', validating: '验证中', rejected: '未通过晋升', failed: '执行失败',
  shadow: '前瞻影子验证', shadow_validation: '前瞻影子验证', active: '已启用',
  rules: '人工规则运行', fallback: '已回退', paused: '已暂停', unavailable: '暂不可用',
  data_not_ready: '数据尚未就绪', rules_unvalidated: '规则研究 · 尚未验证', data_rejected: '行情已隔离',
  fit_completed: '已完成拟合', development_passed: '开发验证通过', holdout_passed: '留出验证通过',
  forward_shadow: '前向影子验证', suspended_or_rolled_back: '已暂停或回退',
}
export function statusLabel(value) { return LEDGER_STATUS[value] || value || '未记录' }
export function reviewStatusLabel(value, { nextDay = false } = {}) {
  if (value === 'pending') return nextDay ? '尚未到期' : '待处理（到期或执行未确认）'
  if (['pending_data', 'missing_data', 'incomplete'].includes(value)) return '证据待补'
  return statusLabel(value)
}
const REVIEW_REASONS = {
  point_in_time_price_limit_missing: '缺少信号当时的涨停价、前收盘价或适用涨跌幅规则，不能核验模拟成交。',
  signal_quote_missing_or_stale: '信号当时的行情时间缺失或不符合30秒时效要求，不能核验模拟成交。',
  signal_price_missing: '原信号参考价缺失或无效，无法计算价格变化。',
  signal_reference_source_time_missing: '原信号参考价的行情时间缺失，无法核验价格观察基准。',
  signal_reference_source_time_in_future: '参考行情时间晚于信号时间，不能作为当时的价格观察基准。',
  signal_reference_price_unverified: '冻结行情价格缺失或与信号参考价不一致，无法核验价格观察基准。',
  incomplete_minute_path: '信号后至目标收盘的分钟数据不完整，等待补齐价格路径。',
  entry_minute_bars_missing: '缺少信号当日的分钟数据，等待补齐。',
  target_close_minute_missing: '缺少目标交易日的收盘分钟或对应观察路径，等待补齐。',
  daily_close_marks_missing: '缺少观察区间内的每日收盘价格，等待补齐。',
  first_complete_minute_missing: '缺少信号后的首个完整分钟，无法核验模拟入场。',
  exit_minute_bars_missing: '缺少模拟退出所需的分钟数据，暂不能计算完整交易收益。',
  post_target_minute_path_missing: '目标退出时间之后的分钟路径有缺口，模拟持仓尚未结算。',
  suspended_or_unavailable_at_signal: '信号发出时停牌或不可交易，未模拟成交。',
  limit_up_queue_liquidity_or_slippage: '首个入场分钟未通过涨停排队、成交量或滑点等成交条件，未模拟成交。',
  suspended_limit_down_or_exit_slippage: '停牌、跌停、成交量或滑点等条件阻止模拟退出，持仓尚未结算。',
  source_price_limit_conflicts_with_board_rule: '信号当时的涨停价与板块规则冲突，不能核验模拟成交。',
  price_limit_or_corporate_action_unverifiable: '涨跌停制度或除权等公司行为无法核验，相关价格与成交结论暂不可确认。',
  possible_corporate_action_or_discontinuous_bars: '价格路径疑似存在除权等公司行为或不连续数据，暂不据此计算完整结果。',
  suspended_path_or_inactive_target_session: '观察路径存在停牌，或目标交易日全天无成交，价格观察结果不可用。',
  no_fill: '未满足模拟成交条件，没有已实现的模拟交易收益。',
}
export function reviewReasonLabel(value) {
  return present(value) ? Object.hasOwn(REVIEW_REASONS, value) ? REVIEW_REASONS[value] : String(value) : '未记录'
}
export function visibleReviews(rows, { includeControls = false } = {}) {
  if (!Array.isArray(rows)) return []
  return includeControls ? rows : rows.filter(row => row.selected === true)
}
export function reviewProgress(rows = []) {
  const result = { total: rows.length, concluded: 0, waiting: 0, notRun: 0, incomplete: 0, failed: 0, other: 0 }
  for (const row of rows) {
    const key = ['complete', 'completed', 'reviewed', 'mature', 'mature_price_pattern', 'no_fill'].includes(row.status) ? 'concluded'
      : ['pending', 'pending_review', 'not_due'].includes(row.status) ? 'waiting'
        : ['due', 'review_not_run'].includes(row.status) ? 'notRun'
          : ['missing_data', 'pending_data', 'incomplete', 'unverified', 'insufficient', 'calendar_unavailable'].includes(row.status) ? 'incomplete'
            : row.status === 'failed' ? 'failed' : 'other'
    result[key]++
  }
  return result
}
export function learningEffect(state = {}) {
  const source = state.effectiveRankSource
  if (source === 'rules') return { type: 'warning', label: '当前交易候选由人工规则排序',
    detail: state.shadowVersion ? '候选模型仍在影子验证，尚未用于当前推荐排序。' : '尚无已启用的学习模型；复盘记录不会自动成为已生效的模型改进。' }
  if (source === 'champion' || source === 'rollback') return { type: 'info',
    label: source === 'rollback' ? '交易候选使用回退模型排序' : '交易候选使用已启用模型排序',
    detail: `生效版本：${state.effectiveRankVersion || state.championVersion || '未记录'}。新复盘结果仍需通过训练与晋升检验后才会改变该版本。` }
  return { type: 'warning', label: '交易候选排序来源尚未确认', detail: '尚未取得实际生效模型状态，不能据复盘条数判断模型已学习或已改进。' }
}
export function ledgerPercent(value, digits = 2) {
  return present(value) && Number.isFinite(Number(value)) ? `${(Number(value) * 100).toFixed(digits)}%` : '—'
}
// Next-day price observations are saved in percentage points, unlike the
// decimal returns from the simulated order ledger.
export function priceObservationPercent(value) {
  return present(value) && Number.isFinite(Number(value)) ? `${Number(value).toFixed(2)}%` : '未取得'
}
export function ledgerPrice(value) { return present(value) && Number.isFinite(Number(value)) && Number(value) > 0 ? Number(value).toFixed(2) : '—' }

const evidenceClock = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
const evidenceNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 4 })
export function formatStrategyEvidence(value) {
  if (value == null) return '未取得'
  if (Array.isArray(value)) {
    if (value.length && value.every(p => p && Number.isFinite(p.price) && Number.isFinite(Date.parse(p.sourceTime)))) {
      return value.map(p => evidenceClock.format(new Date(p.sourceTime)) + ' ' + ledgerPrice(p.price)).join(' → ')
    }
    return value.map(formatStrategyEvidence).join('、')
  }
  if (typeof value === 'number') return evidenceNumber.format(value)
  if (typeof value === 'object') return Object.entries(value).map(([key, item]) => key + ' = ' + formatStrategyEvidence(item)).join('，')
  return String(value)
}
export function recordQuoteCode(value) {
  const raw = String(value || '').trim().toUpperCase()
  const match = /^(?:(SH|SZ))?([036]\d{5})(?:\.(SH|SZ))?$/.exec(raw)
  if (!match) return ''
  const [, prefix, code, suffix] = match
  const market = code[0] === '6' ? 'SH' : 'SZ'
  return (prefix && prefix !== market) || (suffix && suffix !== market) ? '' : code
}
export function recordQuoteCodes(codes = []) { return [...new Set(codes.map(recordQuoteCode).filter(Boolean))] }
function positivePrice(value) {
  return ['number', 'string'].includes(typeof value) && present(value) && Number.isFinite(Number(value)) && Number(value) > 0 ? Number(value) : null
}
function evidenceTime(value) {
  if (typeof value !== 'string' || !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return null
  const stamp = Date.parse(value)
  return Number.isFinite(stamp) ? stamp : null
}
export function signalPriceComparison(signal = {}, quote = null) {
  const baseline = positivePrice(signal.signalPrice)
  const code = recordQuoteCode(signal.code)
  const matchedQuote = quote && code && recordQuoteCode(quote.code) === code ? quote : null
  const latest = positivePrice(matchedQuote?.price)
  const result = { available: false, baseline, latest, delta: null, percent: null, direction: 'flat', sourceTime: matchedQuote?.sourceTime || '', source: matchedQuote?.source || '', reason: '' }
  if (baseline === null) return { ...result, reason: '精选参考价缺失，暂不比较' }
  if (latest === null) return { ...result, reason: '最新报价未取得，暂不比较' }
  const decisionAt = evidenceTime(signal.decisionAt), sourceAt = evidenceTime(matchedQuote.sourceTime)
  if (decisionAt === null) return { ...result, reason: '入选时间未记录，暂不比较' }
  if (sourceAt === null) return { ...result, reason: '行情时间未取得，暂不比较' }
  if (sourceAt < decisionAt) return { ...result, reason: '行情早于本次精选，暂不比较' }
  const difference = latest - baseline
  const delta = Math.abs(difference) < 1e-10 ? 0 : difference
  return { ...result, available: true, delta, percent: delta / baseline, direction: delta > 0 ? 'up' : delta < 0 ? 'down' : 'flat' }
}
export function publicationPriceComparison(stock = {}, publication = {}, quote = null) {
  // Prices belong to their provider timestamp. Saving or restoring a publication
  // later does not move that price's comparison baseline.
  let referenceAt = stock.sourceTime
  if (evidenceTime(referenceAt) === null) {
    // A dated completed-session close is usable from that session's close.
    // This boundary is used only for comparison, never presented as quote time.
    referenceAt = /^\d{4}-\d{2}-\d{2}$/.test(stock.sourceTime || '') && /收盘/.test(stock.basisLabel || '')
      ? stock.sourceTime + 'T15:00:00+08:00' : publication.asOf
  }
  return signalPriceComparison({ code: stock.code, signalPrice: stock.price, decisionAt: referenceAt }, quote)
}
export function ledgerSigned(value, digits = 2) {
  if (!present(value) || !Number.isFinite(Number(value))) return '—'
  const rounded = Number(Number(value).toFixed(digits))
  return `${rounded > 0 ? '+' : ''}${rounded.toFixed(digits)}`
}
export function createRecordQuoteLoader({ fetchQuotes, onState = () => {} }) {
  let disposed = false, generation = 0
  let state = { loading: false, quotes: {}, error: '' }
  const emit = patch => { state = { ...state, ...patch }; if (!disposed) onState({ ...state }) }
  function cancel({ clear = false } = {}) {
    generation++
    if (!disposed) emit({ loading: false, error: '', ...(clear ? { quotes: {} } : {}) })
  }
  async function load(rawCodes) {
    if (disposed) return
    const codes = recordQuoteCodes(rawCodes), token = ++generation
    if (!codes.length) { emit({ loading: false, quotes: {}, error: '' }); return }
    emit({ loading: true, error: '' })
    try {
      const payload = await fetchQuotes(codes)
      if (disposed || token !== generation) return
      const quotes = {}
      for (const [key, quote] of Object.entries(payload?.quotes || {})) {
        const code = recordQuoteCode(quote?.code || key)
        if (code && codes.includes(code)) quotes[code] = { ...quote, code }
      }
      const errors = Array.isArray(payload?.errors) ? payload.errors.filter(Boolean).map(String) : []
      emit({ quotes, error: errors.length ? errors.join('；') : codes.some(code => !quotes[code]) ? '部分股票暂未取得报价，可稍后刷新。' : '' })
    } catch (failure) {
      if (!disposed && token === generation) emit({ error: `${failure?.message || String(failure)}。已取得报价仍按原行情时间显示。` })
    } finally {
      if (!disposed && token === generation) emit({ loading: false })
    }
  }
  function dispose() { disposed = true; generation++ }
  return { load, cancel, dispose }
}
export function shanghaiDate(value) {
  if (!value) return ''
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value
  const parsed = Date.parse(value)
  if (!Number.isFinite(parsed)) return ''
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(parsed)
  const part = name => parts.find(item => item.type === name)?.value || ''
  return `${part('year')}-${part('month')}-${part('day')}`
}
export function flattenSignals(payload = {}) {
  return (payload.items || []).flatMap(run => {
    const signals = Array.isArray(run.signals) ? run.signals : [run]
    return signals.map(signal => ({
      ...signal,
      runId: signal.runId || run.runId || run.run_id || '',
      displayRunId: signal.displayRunId || run.displayRunId || '',
      slot: signal.slot || run.slot || run.scanSlot || '',
      modelVersion: signal.modelVersion || signal.algorithmVersion || run.modelVersion || run.algorithmVersion || '',
      decisionAt: signal.decisionAt || signal.timestamp || run.asOf || run.as_of || '',
      date: signal.signalDate || shanghaiDate(signal.decisionAt || run.asOf || run.as_of),
      code: signal.code || signal.symbol?.code || (typeof signal.symbol === 'string' ? signal.symbol : ''),
      official: signal.official ?? run.official ?? false,
    }))
  })
}
export function nextDaySignalOf(signal = {}) {
  const candidate = signal.snapshot || signal.features?.candidate || signal.candidate || signal.features || {}
  return candidate.nextDaySignal || signal.nextDaySignal || null
}
export function isNextDaySelection(signal = {}) {
  return signal.nextDaySelected === true || signal.nextDayContinuationSelected === true || nextDaySignalOf(signal)?.selected === true
}
export function isDailySelection(signal = {}) {
  return signal.dailySelected === true || (Array.isArray(signal.recommendationKinds) && signal.recommendationKinds.includes('daily_condition'))
}
export function isOpportunitySelection(signal = {}) {
  return signal.opportunitySelected === true || signal.recommendationKinds?.includes('opportunity_recommendation') === true
}
// The current view is tied to the displayed, persisted scan. A missing run must
// never silently fall back to unrelated history, including an empty opportunity list.
export function recordDisplayPayload(payload = {}, { scope = 'history', runId = '', opportunityOnly = false, displayedStocks = null } = {}) {
  if (scope !== 'current') return payload
  if (!runId) return { ...payload, items: [] }
  const matching = flattenSignals(payload).filter(signal => (signal.displayRunId || signal.runId) === runId)
  if (!Array.isArray(displayedStocks)) return { ...payload, items: matching.filter(signal => !opportunityOnly || isOpportunitySelection(signal)) }
  const displayed = new Map(displayedStocks.map(row => [row.code, row]))
  return { ...payload, items: matching.filter(signal => {
    const kinds = displayed.get(recordQuoteCode(signal.code))?.kinds || []
    return (kinds.includes('focus') && isFocusObservation(signal))
      || (kinds.includes('first_board') && isNextDaySelection(signal) && nextDaySignalOf(signal)?.queue === 'first_board')
      || (kinds.includes('opportunity') && isOpportunitySelection(signal))
      || (kinds.includes('primary') && (signal.selected === true || isDailySelection(signal)))
  }).map(signal => ({ ...signal, displayEntry: displayed.get(recordQuoteCode(signal.code))?.limitEntry })) }
}
export function isFocusObservation(signal = {}) {
  return signal.marketBriefFocus === true || signal.recommendationKinds?.includes('market_brief_focus') === true
}

export function displayedRecordStocks(focusStocks, opportunityCards, primaryPicks, firstBoardPicks = []) {
  const stocks = new Map()
  function add(pick, kind) {
    const code = recordQuoteCode(pick?.symbol?.code || pick?.code)
    if (!code) return
    if (!stocks.has(code)) stocks.set(code, { code, name: pick.symbol?.name || pick.name || code, kinds: [] })
    const evidence = pick.limitEntry || pick.nextDaySignal?.limitEntry
    if (evidence) stocks.get(code).limitEntry = evidence
    const kinds = stocks.get(code).kinds
    if (!kinds.includes(kind)) kinds.push(kind)
  }
  for (const stock of focusStocks) add(stock, 'focus')
  for (const pick of firstBoardPicks) add(pick, 'first_board')
  for (const card of opportunityCards) add(card.pick, 'opportunity')
  for (const pick of primaryPicks) add(pick, 'primary')
  return [...stocks.values()]
}

export function nextDayQueueLabel(signal = {}) {
  return signal.queue === 'first_board' ? '未触板潜伏' : signal.queue === 'continuation' ? '已触板延续' : '次日观察（旧版未分队列）'
}
export function nextDayTouchLabel(signal = {}) {
  const touched = signal.touchedLimitToday ?? signal.features?.touchedLimitToday
  return touched === true ? '已触板' : touched === false ? '未触板' : '触板状态未知'
}
export function savedRecommendationSummary(run = {}) {
  const execution = primaryRecommendationPicks(run)
  const primary = Array.isArray(run.nextDayWatchlist) ? run.nextDayWatchlist : []
  const continuation = Array.isArray(run.nextDayContinuationWatchlist) ? run.nextDayContinuationWatchlist : []
  const codeOf = pick => recordQuoteCode(pick?.symbol?.code || pick?.code) || String(pick?.symbol?.code || pick?.code || '')
  const count = picks => new Set(picks.map(codeOf).filter(Boolean)).size
  return { saved: count(execution), execution: count(execution), primary: count(primary), continuation: count(continuation),
    splitQueues: Array.isArray(run.nextDayContinuationWatchlist) || primary.some(pick => pick.nextDaySignal?.queue === 'first_board') }
}
export function isDailyPrimaryRun(run = {}) {
  return run.primarySelectionMode === 'daily_conditional' && run.primaryObjective === 'daily_structure_to_next_session'
}
export function isDailyPrimaryPick(pick = {}) {
  return pick.dailySignal?.taskId === 'daily_structure_to_next_session'
}
export function isDailyObservationPick(pick = {}) {
  return pick.status === 'daily_observation' || pick.observationOnly === true || pick.dailySignal?.observationOnly === true
}
export function dailyObservationPicks(run = {}, profile = 'regular') {
  const byProfile = run.dailyProfileCandidates?.[profile]
  const candidates = Array.isArray(byProfile) ? byProfile : Array.isArray(run.dailyCandidates) ? run.dailyCandidates : []
  return candidates.filter(pick => isDailyObservationPick(pick)
    && !['invalidated', 'withdrawn'].includes(pick.dailyCurrentSignalState || pick.dailySignal?.currentSignalState || pick.currentSignalState))
}
export function primaryRecommendationPicks(run = {}, profile = 'regular') {
  const byProfile = run.profileCandidates?.[profile]
  const candidates = Array.isArray(byProfile) ? byProfile : Array.isArray(run.candidates) ? run.candidates : []
  return candidates.filter(pick => {
    if (isDailyObservationPick(pick)) return false
    if (['invalidated', 'withdrawn', 'research'].includes(pick.currentSignalState)) return false
    if (isDailyPrimaryRun(run)) return isDailyPrimaryPick(pick)
      && !['invalidated', 'withdrawn', 'observation'].includes(pick.dailyCurrentSignalState || pick.dailySignal?.currentSignalState)
      && pick.dailyProfileDecision?.[profile]?.entryEligible === true && pick.entryEligible !== false
    if (isDailyPrimaryPick(pick)) return false
    // Saved old records keep their original contract. Never promote a research
    // queue, or claim that a missing admission passed the new contract.
    if (!pick.primaryAdmission) return !run.recommendationPolicy
      && !['daily_observation', 'mixed_intraday_and_daily_observation'].includes(run.primarySelectionMode)
    return pick.primaryAdmission.eligible === true
      && pick.precisionDecision?.profiles?.[profile]?.entryEligible !== false
  })
}
export function primaryRecommendationState(pick = {}) {
  if (isDailyObservationPick(pick)) return '日线观察'
  const savedState = isDailyPrimaryPick(pick) ? pick.dailyCurrentSignalState || pick.dailySignal?.currentSignalState : pick.currentSignalState
  const state = { new: '首次入选', continuing: '持续跟踪', continued: '持续跟踪', invalidated: '已失效', withdrawn: '已撤销', research: '研究观察', observation: '研究观察' }[savedState]
  return state || (isDailyPrimaryPick(pick) ? '日线条件推荐'
    : pick.primaryAdmission?.eligible === true ? '已通过准入' : '旧版候选 · 未按新准入复核')
}
const primaryAdmissionReasonLabels = {
  minute_lineage_not_verified: '完整分钟数据来源尚未核验',
  minute_window_missing_future_or_stale: '完整分钟数据缺失、时间超前或已过期',
  S_source_missing_stale_or_misaligned: '板块数据缺失、已过期或未与分钟窗口对齐',
  F_source_missing_stale_or_misaligned: '资金数据缺失、已过期或未与分钟窗口对齐',
  active_flow_classification_missing_or_stale: '主动买卖分类数据缺失或已过期',
  sector_resonance_not_confirmed: '板块共振尚未确认',
  fund_direction_not_confirmed: '资金方向尚未确认',
  minute_structure_not_confirmed: '分钟价格结构尚未确认',
  relative_volume_not_confirmed: '同刻相对成交量尚未确认',
  latest_completed_minute_failed_breakout: '最近完整分钟出现突破失败',
  whole_market_breadth_unavailable_or_stale: '全市场涨跌分布数据缺失、覆盖不足或已过期',
  weak_market_primary_entries_paused: '历史规则记录：市场偏弱，当时暂停新增主推荐',
  verified_weak_market_reduced_risk_budget: '市场偏弱；满足全部个股条件后，执行弱市减半总风险预算',
  verified_weak_market_observation_risk: '市场偏弱；保留日线风险观察，未获得正式推荐资格',
}
export function primaryAdmissionReasons(reasons = []) {
  return (Array.isArray(reasons) ? reasons : [reasons]).filter(Boolean)
    .map(reason => primaryAdmissionReasonLabels[reason] || reason)
}
export function marketBreadthSummary(market = {}) {
  if (market.available !== true) return '未取得有效广度，市场环境保持未知'
  if (market.status === 'weak_market_veto') return '历史规则记录：广度偏弱，当时按旧规则否决'
  if (market.marketRiskState === 'weak' || market.status === 'observed_weak') {
    return '已核验市场偏弱；日线保留风险观察，正式候选通过全部个股条件后执行弱市减半总风险预算'
  }
  if (market.passed === false) return '历史记录显示市场广度条件未通过'
  return '本轮市场广度已核验，未标记弱市风险'
}
export function firstRecommendationEvidence(pick = {}) {
  // Only persisted first-reference fields establish the anchor. Do not fall
  // back to this refresh's time or price, even for a continuing recommendation.
  const daily = isDailyPrimaryPick(pick)
  const value = daily ? pick.dailyFirstReferencePrice ?? pick.dailySignal?.firstReferencePrice : pick.firstReferencePrice
  return {
    time: (daily ? pick.dailyFirstReferenceTime || pick.dailySignal?.firstReferenceTime : pick.firstReferenceTime) || null,
    price: value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value)) && Number(value) > 0 ? Number(value) : null,
  }
}
export function signalSelectionLabel(signal = {}) {
  const nextDay = nextDaySignalOf(signal)
  const candidate = signal.snapshot || signal.features?.candidate || signal.candidate || signal.features || signal
  if (isOpportunitySelection(signal)) return candidate.opportunity?.channel === 'E' ? '早期启动 · 机会研究'
    : candidate.opportunity?.channel === 'M' ? '主升确认 · 机会研究' : '机会研究推荐'
  const state = isDailyPrimaryPick(candidate) ? candidate.dailyCurrentSignalState || candidate.dailySignal?.currentSignalState : candidate.currentSignalState
  if (['invalidated', 'withdrawn'].includes(state)) return primaryRecommendationState(candidate)
  if (isFocusObservation(signal) && !signal.selected && !isDailySelection(signal)) {
    const limit = signal.displayEntry || candidate.marketBriefFocus?.limitEntry
    if (limit?.status === 'at_limit') return '已涨停 · 题材风向标'
    if (limit?.status === 'touched_limit') return '曾触板 · 题材风向标'
    if (nextDay?.queue !== 'first_board' || !isNextDaySelection(signal)) return '重点观察'
  }
  if (isDailyObservationPick(candidate)) return '日线观察'
  if (nextDay?.queue === 'first_board' && isNextDaySelection(signal) && !isDailySelection(signal)
      && !signal.selected && (nextDay.limitEntry || signal.displayEntry)?.eligible === true) return '涨停前观察'
  return isDailySelection(signal) ? '日线条件推荐' : signal.selected === true ? '交易条件候选' : isNextDaySelection(signal)
    ? nextDay?.queue ? `${nextDayQueueLabel(nextDay)}观察` : '次日观察' : '对照'
}
export function nextDayPatternValue(review = {}, key) {
  // Incomplete evidence is unknown, never a failed limit-up prediction.
  if (review.status !== 'mature_price_pattern' || typeof review[key] !== 'boolean') return '—'
  return review[key] ? '是' : '否'
}
export function groupSignals(payload, { includeControls = false } = {}) {
  const groups = new Map(), seen = new Set()
  for (const signal of flattenSignals(payload)) {
    const candidate = signal.snapshot || signal.features?.candidate || signal.candidate || signal.features || signal
    const wasPrimary = ['invalidated', 'withdrawn'].includes(candidate.currentSignalState || candidate.dailyCurrentSignalState || candidate.dailySignal?.currentSignalState)
    if (!includeControls && !isFocusObservation(signal) && signal.selected !== true && !isOpportunitySelection(signal) && !isDailySelection(signal) && !isNextDaySelection(signal) && !wasPrimary) continue
    const signalId = signal.signalId || signal.signal_id
    if (signalId && seen.has(signalId)) continue
    if (signalId) seen.add(signalId)
    const key = `${signal.date}|${signal.code}|${signal.modelVersion}`
    if (!groups.has(key)) groups.set(key, { key, date: signal.date, code: signal.code, name: signal.name || signal.code, modelVersion: signal.modelVersion, signals: [] })
    groups.get(key).signals.push(signal)
  }
  for (const group of groups.values()) group.signals.sort((a, b) => (Date.parse(a.decisionAt) || 0) - (Date.parse(b.decisionAt) || 0))
  return [...groups.values()].sort((a, b) => b.date.localeCompare(a.date) || a.code.localeCompare(b.code))
}
export function reviewReturn(row = {}) {
  const fillStatus = row.fillStatus || row.fill_status
  if (['unfilled', 'not_filled', 'pending', 'missing_data', 'unavailable_at_signal', 'not_filled_within_five_minutes', 'simulated_entry_exit_blocked', 'unverified'].includes(fillStatus)) return '—'
  return ledgerPercent(row.simulatedNetReturn ?? row.simulated_net_return)
}
export function learningProgress(value, minimum) {
  if (!present(value) || !present(minimum) || !Number.isFinite(Number(value)) || Number(minimum) <= 0) return 0
  return Math.max(0, Math.min(100, Number(value) / Number(minimum) * 100))
}
