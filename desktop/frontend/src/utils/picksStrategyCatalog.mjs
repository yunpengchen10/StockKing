export const STRATEGY_CHOICES_KEY = 'stock-king.picks.strategy-choices.v1'
export const PINNED_STRATEGY_KEY = 'stock-king.picks.pinned-strategy.v1'

// Names are available before the local engine starts. Versions and rule
// fingerprints belong to the engine catalogue used to submit the scan.
const builtinNames = new Map([
  ['trend_space', '趋势空间'],
  ['theme_lead', '题材先手'],
  ['divergence_strength', '分歧转强'],
  ['countertrend_leader', '逆势领涨'],
])

const builtinId = /^[a-z][a-z0-9_]{0,63}$/u
const customId = /^custom\.[a-z0-9][a-z0-9_-]{0,47}$/u
const ruleVersion = /^[a-zA-Z0-9._-]{1,32}$/u

function validId(id) {
  return typeof id === 'string' && id !== 'all' && (builtinId.test(id) || customId.test(id))
}

export function validateStrategyCatalog(response) {
  if (!Array.isArray(response?.items)) throw new Error('未取得有效的策略目录。')
  const seen = new Set()
  for (const row of response.items) {
    if (!validId(row?.id) || seen.has(row.id) || typeof row.builtin !== 'boolean'
        || row.builtin !== builtinId.test(row.id) || typeof row.enabled !== 'boolean'
        || typeof row.name !== 'string' || !row.name.trim()
        || typeof row.version !== 'string' || !ruleVersion.test(row.version)) {
      throw new Error('策略目录含有重复或无效的策略记录。')
    }
    if (builtinNames.has(row.id) && !row.enabled) throw new Error('内置策略状态无效。')
    seen.add(row.id)
  }
  for (const id of builtinNames.keys()) {
    if (!seen.has(id)) throw new Error('策略目录不完整，尚未取得全部内置打法。')
  }
  return response
}

function displayChoices(items) {
  return items.map(({ id, name, enabled, builtin, version }) => ({ id, name, enabled, builtin, version }))
}

export function readStrategyChoices(storage) {
  try {
    const cached = validateStrategyCatalog(JSON.parse(storage.getItem(STRATEGY_CHOICES_KEY)))
    return displayChoices(cached.items)
  } catch {
    return Array.from([['flow_heat', '资金与热点'], ...builtinNames], ([id, name]) => ({ id, name, enabled: true, builtin: true }))
  }
}

export function cacheStrategyChoices(storage, items) {
  try {
    validateStrategyCatalog({ items })
    storage.setItem(STRATEGY_CHOICES_KEY, JSON.stringify({ items: displayChoices(items) }))
  } catch {
    // A failed read or storage write leaves the previous verified list intact.
  }
}

export function readPinnedStrategy(storage) {
  try {
    const id = storage.getItem(PINNED_STRATEGY_KEY)
    return validId(id) ? id : ''
  } catch {
    return ''
  }
}

export function savePinnedStrategy(storage, id) {
  if (id !== '' && !validId(id)) throw new Error('无法置顶无效的策略。')
  try {
    if (id === '') storage.removeItem(PINNED_STRATEGY_KEY)
    else storage.setItem(PINNED_STRATEGY_KEY, id)
  } catch {
    throw new Error('无法保存置顶设置，请检查本地存储后重试。')
  }
}
