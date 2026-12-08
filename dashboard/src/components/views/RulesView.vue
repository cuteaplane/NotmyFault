<script setup>
import CircularProgress from '../CircularProgress.vue'
import { normalizeWorkflow, walkGraphActions, getGraphTriggers } from '../../lib/workflowGraph'
import { computed, nextTick, onActivated, onMounted, onUnmounted, ref, watch } from 'vue'
import { store } from '../../lib/store'
import { cancelRun, runRule } from '../../lib/api'
import { approveRuleBeforeEditing, saveRulesWithApproval } from '../../lib/ruleSave'
import { snackbar } from '../../lib/notify'
import { alertDialog, confirmDialog } from '../../lib/dialog'
import { validateRuleGraph } from '../../lib/utils'
import { buildAllTestInputFields, ensureRuleBindingIds } from '../../lib/bindings'
import { summarizeRuleChanges } from '../../lib/ruleDiff'
import { automationTemplates, createQuickDraft, instantiateTemplate, templateAvailability } from '../../lib/automationTemplates'
import RuleEditor from '../RuleEditor.vue'
import QuickCreateDialog from '../QuickCreateDialog.vue'
import TestRunDialog from '../TestRunDialog.vue'
import BaseDialog from '../BaseDialog.vue'
import LogsView from './LogsView.vue'
import SegmentedTabs from '../SegmentedTabs.vue'

const automationSection = ref(store.pendingAutomationSection || 'rules')
const activeRuleIndex = ref(null)
let editorAdminKeyPassword = ''
let originalRuleSnapshot = ''
const draftRule = ref(null)
const baseline = ref('')
const pendingRuleIndex = ref(null)
const activeManualRun = ref(store.activeManualRun)
const runningRuleIndex = computed(() => pendingRuleIndex.value ?? activeManualRun.value?.index ?? null)
watch(() => store.activeManualRun, run => { activeManualRun.value = run })
const testPreparation = ref(null)
const pendingEditorNodeId = ref('')
const activeRule = computed(() => draftRule.value)
const isDirty = computed(() => !!draftRule.value && JSON.stringify(draftRule.value) !== baseline.value)
const baselineRule = computed(() => {
  try { return baseline.value ? JSON.parse(baseline.value) : null }
  catch { return null }
})
const draftChangeSummary = computed(() => summarizeRuleChanges(baselineRule.value, draftRule.value))
const draftChangeText = computed(() => draftChangeSummary.value.join('、') || '规则内容已修改')
const isTestingActiveRule = computed(() => runningRuleIndex.value !== null)
const draftHistory = ref([])
const draftHistoryIndex = ref(-1)
const draftHistoryPending = ref(false)
const canUndoDraft = computed(() => draftHistoryPending.value || draftHistoryIndex.value > 0)
const canRedoDraft = computed(() => !draftHistoryPending.value && draftHistoryIndex.value >= 0 && draftHistoryIndex.value < draftHistory.value.length - 1)
let draftHistoryTimer = null
let applyingDraftHistory = false
const DRAFT_RECOVERY_KEY = 'notmyfault.ruleDraft.v1'
const DRAFT_RECOVERY_VERSION = 2
const TEST_DATA_KEY = 'notmyfault.ruleTestData.v1'

const showCreatePanel = ref(false)
const showQuickCreate = ref(false)
const quickCreateReturnFocus = ref(null)
const createPanelVisible = computed(() => (
  !store.configError && store.aiDrafting.enabled && (!store.configData.rules.length || showCreatePanel.value)
))

const ruleQuery = ref('')
const matchingRules = computed(() => {
  const query = ruleQuery.value.trim().toLowerCase()
  return store.configData.rules.map((rule, index) => ({ rule, index })).filter(({ rule }) =>
    !query || [rule.name, rule.folder, triggerSummary(rule), ...(rule.workflow.nodes || []).map(action => store.schema.actions[action.type]?.name || action.name || action.type)]
      .some(value => String(value || '').toLowerCase().includes(query)),
  )
})
const ruleFolders = computed(() => {
  const folders = new Map()
  matchingRules.value.forEach(({ rule, index }) => {
    const name = String(rule.folder || '未分类')
    if (!folders.has(name)) folders.set(name, [])
    folders.get(name).push({ rule, index })
  })
  return [...folders]
})
const availableFolders = computed(() => [...new Set(
  store.configData.rules
    .map(rule => String(rule.folder || '').trim())
    .filter(name => name && name !== '未分类'),
)].sort((a, b) => a.localeCompare(b, 'zh-CN')))

function clone(value) { return JSON.parse(JSON.stringify(value)) }
function visitRuleNodes(rule, visitor) {
  walkGraphActions(rule.workflow, node => { if (node.type !== 'trigger') visitor(node, 'action') })
  getGraphTriggers(rule).forEach(node => visitor(node, 'trigger'))
}

function sensitiveParamNames(node, kind) {
  const catalog = kind === 'trigger' ? store.schema.triggers : store.schema.actions
  return (catalog?.[node?.type]?.params || [])
    .filter(param => param.sensitive)
    .map(param => param.name)
}
function sanitizedRuleForRecovery(rule) {
  const sanitized = clone(rule)
  const sensitiveVariables = new Set((sanitized.variables || []).filter(item => item.sensitive).map(item => item.id))
  for (const field of ['constants', 'variables']) {
    for (const item of sanitized[field] || []) {
      if (item.sensitive) { delete item.value; delete item.initial }
    }
  }
  visitRuleNodes(sanitized, (node, kind) => {
    if (node.type === 'set_variable' && sensitiveVariables.has(node.variable)) delete node.value
    if (!node.params || typeof node.params !== 'object') return
    for (const name of sensitiveParamNames(node, kind)) delete node.params[name]
  })
  return sanitized
}
function restoreSensitiveParams(targetRule, currentRule) {
  for (const field of ['constants', 'variables']) {
    const current = new Map((currentRule[field] || []).map(item => [item.id, item]))
    for (const item of targetRule[field] || []) {
      const saved = current.get(item.id)
      if (item.sensitive && saved) {
        for (const key of ['value', 'initial']) if (Object.hasOwn(saved, key)) item[key] = clone(saved[key])
      }
    }
  }
  const currentNodes = new Map()
  visitRuleNodes(currentRule, (node, kind) => {
    if (node.binding_id) currentNodes.set(`${kind}:${node.binding_id}`, node)
  })
  visitRuleNodes(targetRule, (node, kind) => {
    const current = node.binding_id ? currentNodes.get(`${kind}:${node.binding_id}`) : null
    if (!current || current.type !== node.type) return
    if (node.type === 'set_variable' && targetRule.variables?.some(item => item.id === node.variable && item.sensitive) && Object.hasOwn(current, 'value')) node.value = clone(current.value)
    for (const name of sensitiveParamNames(node, kind)) {
      if (!Object.prototype.hasOwnProperty.call(current.params || {}, name)) continue
      if (!node.params || typeof node.params !== 'object') node.params = {}
      node.params[name] = clone(current.params[name])
    }
  })
}
function recoveryBaseline() {
  const rule = baselineRule.value
  return rule ? JSON.stringify(sanitizedRuleForRecovery(rule)) : ''
}
function readSavedTestData() {
  try {
    const value = JSON.parse(localStorage.getItem(TEST_DATA_KEY) || '{}')
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
  } catch { return {} }
}
function savedTestValues(rule, fields) {
  const all = readSavedTestData()
  const saved = all[rule?.rule_id]?.values
  if (!saved || typeof saved !== 'object') return {}
  const safe = Object.fromEntries(fields
    .filter(field => !field.sensitive && Object.prototype.hasOwnProperty.call(saved, field.key))
    .map(field => [field.key, saved[field.key]]))
  if (JSON.stringify(safe) !== JSON.stringify(saved)) {
    all[rule.rule_id] = { ...all[rule.rule_id], values: safe }
    try { localStorage.setItem(TEST_DATA_KEY, JSON.stringify(all)) } catch {}
  }
  return safe
}
function updateSavedTestData(rule, fields, values, remember) {
  if (!rule?.rule_id) return
  try {
    const all = readSavedTestData()
    if (!remember) delete all[rule.rule_id]
    else {
      all[rule.rule_id] = {
        savedAt: Date.now(),
        values: Object.fromEntries(fields
          .filter(field => !field.sensitive && Object.prototype.hasOwnProperty.call(values, field.key))
          .map(field => [field.key, values[field.key]])),
      }
    }
    const recent = Object.entries(all)
      .sort((left, right) => Number(right[1]?.savedAt || 0) - Number(left[1]?.savedAt || 0))
      .slice(0, 50)
    for (const key of Object.keys(all)) delete all[key]
    Object.assign(all, Object.fromEntries(recent))
    localStorage.setItem(TEST_DATA_KEY, JSON.stringify(all))
  } catch {}
}
function readDraftRecovery() {
  try {
    const value = JSON.parse(localStorage.getItem(DRAFT_RECOVERY_KEY) || 'null')
    if (!value || typeof value !== 'object') return null
    if (value.version !== DRAFT_RECOVERY_VERSION) {
      clearDraftRecovery()
      return null
    }
    return value
  } catch { return null }
}
function clearDraftRecovery() {
  try { localStorage.removeItem(DRAFT_RECOVERY_KEY) } catch {}
}
function isBlankNewRule(rule) {
  return !rule.workflow?.nodes?.length
    && !rule.workflow?.edges?.length
    && !rule.variables?.length
    && !rule.constants?.length
    && !rule.concurrency
    && (!rule.name || rule.name === '新规则')
    && (!rule.folder || rule.folder === '未分类')
}
function persistDraftRecovery() {
  if (!draftRule.value) {
    clearDraftRecovery()
    return
  }
  const snapshot = JSON.stringify(draftRule.value)
  if (baseline.value ? snapshot === baseline.value : isBlankNewRule(draftRule.value)) {
    clearDraftRecovery()
    return
  }
  try {
    localStorage.setItem(DRAFT_RECOVERY_KEY, JSON.stringify({
      version: DRAFT_RECOVERY_VERSION,
      ruleId: draftRule.value.rule_id,
      isNew: activeRuleIndex.value === -1,
      baseline: recoveryBaseline(),
      draft: sanitizedRuleForRecovery(draftRule.value),
      savedAt: Date.now(),
    }))
  } catch {}
}
async function restoreDraftRecovery(index) {
  const recovery = readDraftRecovery()
  if (!recovery || !recovery.draft) return
  const matches = index === -1
    ? recovery.isNew === true
    : recovery.ruleId === draftRule.value?.rule_id
  if (!matches) return
  const currentRecoveryBaseline = recoveryBaseline()
  if (index !== -1 && recovery.baseline !== currentRecoveryBaseline) {
    clearDraftRecovery()
    return
  }
  if (index !== -1 && JSON.stringify(recovery.draft) === currentRecoveryBaseline) {
    clearDraftRecovery()
    return
  }
  const restore = await confirmDialog(
    '恢复未保存的草稿吗？',
    'NotmyFault 找到了这条规则上次关闭前的修改。敏感值不保存在草稿中：已有节点使用规则已保存的值，新节点和复制节点需要重新输入敏感值。',
    '恢复草稿',
  )
  if (restore) {
    try {
      const restored = ensureRuleBindingIds(validateRuleGraph(clone(recovery.draft)))
      restoreSensitiveParams(restored, draftRule.value)
      draftRule.value = restored
    } catch (error) {
      await alertDialog('草稿无法恢复', error.message)
    }
  } else clearDraftRecovery()
}
function resetDraftHistory() {
  if (draftHistoryTimer) { clearTimeout(draftHistoryTimer); draftHistoryTimer = null }
  draftHistoryPending.value = false
  draftHistory.value = draftRule.value ? [JSON.stringify(draftRule.value)] : []
  draftHistoryIndex.value = draftHistory.value.length ? 0 : -1
}
function commitDraftHistory() {
  if (!draftRule.value) return
  if (draftHistoryTimer) { clearTimeout(draftHistoryTimer); draftHistoryTimer = null }
  draftHistoryPending.value = false
  const snapshot = JSON.stringify(draftRule.value)
  if (snapshot === draftHistory.value[draftHistoryIndex.value]) return
  draftHistory.value = draftHistory.value.slice(0, draftHistoryIndex.value + 1)
  draftHistory.value.push(snapshot)
  if (draftHistory.value.length > 50) draftHistory.value.shift()
  draftHistoryIndex.value = draftHistory.value.length - 1
  persistDraftRecovery()
}
function scheduleDraftHistory() {
  if (applyingDraftHistory || !draftRule.value) return
  if (draftHistoryTimer) clearTimeout(draftHistoryTimer)
  draftHistoryPending.value = true
  draftHistoryTimer = setTimeout(commitDraftHistory, 300)
}
function applyDraftHistory(index) {
  const snapshot = draftHistory.value[index]
  if (!snapshot) return
  applyingDraftHistory = true
  draftHistoryPending.value = false
  draftHistoryIndex.value = index
  draftRule.value = JSON.parse(snapshot)
  applyingDraftHistory = false
  persistDraftRecovery()
}
function undoDraft() {
  commitDraftHistory()
  if (draftHistoryIndex.value > 0) applyDraftHistory(draftHistoryIndex.value - 1)
}
function redoDraft() {
  if (draftHistoryTimer) commitDraftHistory()
  if (draftHistoryIndex.value < draftHistory.value.length - 1) applyDraftHistory(draftHistoryIndex.value + 1)
}
async function openRule(index) {
  let next
  try { next = ensureRuleBindingIds(validateRuleGraph(clone(store.configData.rules[index]))) }
  catch (error) { await alertDialog('规则无法编辑', error.message); return }
  normalizeWorkflow(next)
  originalRuleSnapshot = JSON.stringify(store.configData.rules[index])
  editorAdminKeyPassword = ''
  showCreatePanel.value = false
  activeRuleIndex.value = index
  draftRule.value = next
  baseline.value = JSON.stringify(draftRule.value)
  await restoreDraftRecovery(index)
  resetDraftHistory()
}
async function addRule(seed = null) {
  let next
  try {
    next = seed ? ensureRuleBindingIds(validateRuleGraph(clone(seed))) : ensureRuleBindingIds({ name: '新规则', folder: '未分类', workflow: { entry: null, nodes: [], edges: [] } })
  } catch (error) { await alertDialog('草稿无法打开', error.message); return }
  normalizeWorkflow(next)
  editorAdminKeyPassword = ''
  showCreatePanel.value = false
  activeRuleIndex.value = -1
  draftRule.value = next
  baseline.value = ''
  if (seed) clearDraftRecovery()
  else await restoreDraftRecovery(-1)
  resetDraftHistory()
}
function createAutomation() {
  if (store.aiDrafting.enabled) showCreatePanel.value = true
  else addRule()
}
async function createWithAi() {
  showCreatePanel.value = false
  store.pendingAiPanel = true
  await addRule()
}
async function leaveEditor() {
  if (isDirty.value && !await confirmDialog('要放弃这些修改吗？', `尚未保存：${draftChangeText.value}。`, '放弃')) return
  activeRuleIndex.value = null
  editorAdminKeyPassword = ''
  draftRule.value = null
  baseline.value = ''
  clearDraftRecovery()
  resetDraftHistory()
}

function openConfigSecurity() {
  store.pendingSettingsSection = 'security'
  window.__nmf?.switchPage?.('settings')
}

function triggerCount(rule) { return getGraphTriggers(rule).length }
function triggerSummary(rule) {
  const triggers = getGraphTriggers(rule)
  if (!triggers.length) return '待创建触发器'
  if (!rule.workflow.edges.some(edge => edge.channel === 'control')) return '触发器待连接执行路径'
  return triggers.map(trigger => store.schema.triggers[trigger.type]?.name || trigger.type).join('、')
}

async function persistRules(nextRules, successMessage, password = '') {
  if (store.configError) throw new Error('规则文件尚未通过完整性检查，请先到安全与权限页面处理。')
  const result = await saveRulesWithApproval(nextRules, password, store.configData.revision)
  if (result?.cancelled) return null
  if (!result?.ok) {
    const details = Array.isArray(result?.details) ? result.details.map(detail => typeof detail === 'string' ? detail : detail.message || detail.code || '').filter(Boolean).join(' · ') : ''
    throw new Error([result?.error || '未知错误', details].filter(Boolean).join('：'))
  }
  const savedRules = Array.isArray(result.rules) ? result.rules : nextRules
  store.configData = { ...store.configData, rules: savedRules, revision: result.revision }
  snackbar(successMessage)
  return savedRules
}
async function doSave(runAfter = false) {
  const password = editorAdminKeyPassword
  editorAdminKeyPassword = ''
  try {
    const nextRules = clone(store.configData.rules)
    let savedIndex = activeRuleIndex.value
    if (savedIndex === -1) {
      nextRules.unshift(clone(draftRule.value))
      savedIndex = 0
    } else {
      savedIndex = nextRules.findIndex(rule => rule.rule_id === draftRule.value.rule_id)
      if (savedIndex < 0) throw new Error('这条规则已被删除，请保留草稿并重新打开规则列表。')
      if (JSON.stringify(nextRules[savedIndex]) !== originalRuleSnapshot) throw new Error('这条规则已在别处修改，请保留草稿并重新打开规则后合并修改。')
      nextRules[savedIndex] = clone(draftRule.value)
    }
    const savedRules = await persistRules(
      nextRules,
      runAfter ? '规则已保存，正在启动测试' : '规则已保存',
      password,
    )
    if (!savedRules) return
    originalRuleSnapshot = JSON.stringify(savedRules[savedIndex])
    activeRuleIndex.value = savedIndex
    draftRule.value = clone(savedRules[savedIndex])
    baseline.value = JSON.stringify(draftRule.value)
    clearDraftRecovery()
    resetDraftHistory()
    if (runAfter) {
      await runManualRule(savedIndex, savedRules[savedIndex])
    }
  } catch (error) {
    alertDialog('保存失败', error.message)
  }
}
async function deleteRule(index) {
  const target = store.configData.rules[index]
  if (!target) return
  const ruleId = target.rule_id
  const snapshot = JSON.stringify(target)
  if (!await confirmDialog('删除这条规则吗？', '此操作将在保存后立即生效。', '删除')) return
  try {
    const nextRules = clone(store.configData.rules)
    const currentIndex = nextRules.findIndex(rule => rule.rule_id === ruleId)
    if (currentIndex < 0) throw new Error('这条规则已被删除。')
    if (JSON.stringify(nextRules[currentIndex]) !== snapshot) throw new Error('这条规则已在别处修改，请重新确认后删除。')
    nextRules.splice(currentIndex, 1)
    const savedRules = await persistRules(nextRules, '规则已删除')
    if (!savedRules) return
    if (draftRule.value?.rule_id === ruleId) leaveEditorAfterDelete()
  } catch (error) {
    alertDialog('删除失败', error.message)
  }
}
async function deleteActiveRule() {
  if (activeRuleIndex.value === -1) { leaveEditorAfterDelete(); return }
  const index = store.configData.rules.findIndex(rule => rule.rule_id === draftRule.value?.rule_id)
  if (index < 0) { await alertDialog('删除失败', '这条规则已被删除。'); return }
  await deleteRule(index)
}
function leaveEditorAfterDelete() {
  editorAdminKeyPassword = ''
  activeRuleIndex.value = null
  draftRule.value = null
  baseline.value = ''
  clearDraftRecovery()
  resetDraftHistory()
}
async function runManualRule(index, ruleSnapshot) {
  if (runningRuleIndex.value !== null) return
  const snapshot = clone(ruleSnapshot)
  const fields = buildAllTestInputFields(snapshot, store.schema)
  testPreparation.value = {
    index,
    snapshot,
    fields,
    savedValues: savedTestValues(snapshot, fields),
  }
}
async function executeManualRule(index, snapshot, testContext) {
  pendingRuleIndex.value = index
  try {
    let watchFromSeq = latestEngineEventSeq()
    const result = await runRule(index, snapshot, testContext)
    if (result?.code === 'missing_test_context') {
      const fields = buildAllTestInputFields(snapshot, store.schema)
      if (fields.length) {
        testPreparation.value = {
          index,
          snapshot,
          fields,
          savedValues: savedTestValues(snapshot, fields),
        }
        return
      }
    }
    if (result.ok) {
      activeManualRun.value = { index, runId: result.run_id || '', ruleName: snapshot?.name || '' }
      store.activeManualRun = activeManualRun.value
      snackbar(result.message ? `测试已启动：${result.message}` : '规则测试已启动')
      startTestWatch(
        snapshot,
        index,
        Number.isInteger(result.action_count) ? result.action_count : (snapshot?.workflow?.nodes || []).length,
        watchFromSeq,
        result.run_id || '',
      )
    }
    else alertDialog('规则测试失败', result.error || '未知错误')
  } catch (error) {
    alertDialog('规则测试失败', error.message)
  } finally {
    pendingRuleIndex.value = null
  }
}
function cancelTestPreparation() {
  testPreparation.value = null
}
async function submitTestPreparation(payload) {
  const preparation = testPreparation.value
  if (!preparation) return
  updateSavedTestData(
    preparation.snapshot,
    payload.fields,
    payload.values,
    payload.remember,
  )
  testPreparation.value = null
  await executeManualRule(preparation.index, preparation.snapshot, payload.context)
}

const testResult = ref(null)

function latestEngineEventSeq() {
  return store.engineEvents.length
    ? store.engineEvents[store.engineEvents.length - 1].seq : 0
}

function startTestWatch(rule, ruleIndex, expected, lastSeq, runId) {
  if (testResult.value?.timer) clearTimeout(testResult.value.timer)
  testResult.value = {
    ruleName: rule?.name || `规则 #${ruleIndex + 1}`,
    ruleId: rule?.rule_id || '',
    ruleIndex,
    runId,
    expected, steps: [], assertions: null, done: false, note: '', cancelling: false,
    lastSeq, timer: null,
  }
  processTestEvents()
  if (testResult.value.done) return
  testResult.value.timer = setTimeout(() => {
    const t = testResult.value
    if (!t || t.done) return
    t.note = t.steps.length
      ? '这次运行耗时较长，仍在后台执行；可以继续等待或停止测试。'
      : '20 秒内还没收到动作结果；可以继续等待、停止测试或到运行记录查看。'
  }, 20000)
}

function failText(err) {
  if (err && typeof err === 'object') return err.message || err.code || JSON.stringify(err)
  return String(err || '').slice(-300)
}

// 动作失败、事件组失败和补救失败都记到同一个 step_id 的失败记录里。
function recordFailedStep(t, ev) {
  const pending = t.steps.find(step => step.stepId === ev.data.step_id && ['waiting', 'running'].includes(step.status))
  if (pending) t.steps = t.steps.filter(step => step !== pending)
  const existing = t.steps.find(step => step.stepId === ev.data.step_id && step.status === 'fail')
  const record = {
    status: 'fail',
    type: ev.data.action_type || pending?.type || existing?.type || '',
    stepId: ev.data.step_id,
    detail: failText(ev.data.error),
    branch: ev.data.branch || pending?.branch || existing?.branch,
    evaluatedBranches: ev.data.evaluated_branches || pending?.evaluatedBranches || existing?.evaluatedBranches || [],
    inputSummary: ev.data.input_summary || existing?.inputSummary || [],
    outputSummary: [],
  }
  if (existing) Object.assign(existing, record)
  else t.steps.push(record)
}

function processTestEvents() {
  const t = testResult.value
  if (!t || t.done) return
  for (const ev of store.engineEvents) {
    if (ev.seq <= t.lastSeq) continue
    t.lastSeq = ev.seq
    if (t.runId ? ev.data?.run_id !== t.runId : ev.data?.rule_name !== t.ruleName) continue
    if (ev.name === 'run.group.selected') {
      let step = t.steps.find(step => step.stepId === ev.data.step_id)
      if (!step) { step = { status: 'running', type: 'event_group', stepId: ev.data.step_id, detail: '' }; t.steps.push(step) }
      step.branch = ev.data.branch
      step.evaluatedBranches = ev.data.evaluated_branches || []
    } else if (ev.name === 'run.step.waiting' || ev.name === 'run.step.resumed') {
      const step = t.steps.find(step => step.stepId === ev.data.step_id && step.status === 'waiting')
      if (step) { step.status = ev.name === 'run.step.resumed' ? 'running' : 'waiting'; step.detail = ev.data.reason || '' }
      else if (ev.name === 'run.step.waiting') t.steps.push({ status: 'waiting', type: ev.data.action_type || 'event_group', stepId: ev.data.step_id, detail: ev.data.reason || '等待事件组合' })
    } else if (ev.name === 'action_executed') {
      const groupStep = ev.data.action_type === 'event_group' ? t.steps.find(step => step.stepId === ev.data.step_id) : null
      if (groupStep) t.steps = t.steps.filter(step => step !== groupStep)
      t.steps = t.steps.filter(step => !(step.stepId === ev.data.step_id && ['waiting', 'running'].includes(step.status)))
      t.steps.push({
        status: 'ok', type: ev.data.action_type, stepId: ev.data.step_id, detail: '',
        branch: ev.data.branch || groupStep?.branch, evaluatedBranches: ev.data.evaluated_branches || groupStep?.evaluatedBranches || [],
        inputSummary: ev.data.input_summary || [],
        outputSummary: ev.data.output_summary || [],
      })
    } else if (ev.name === 'action_skipped') {
      t.steps.push({ status: 'skipped', type: ev.data.action_type, stepId: ev.data.step_id, detail: '引用的运行数据不可用，已跳过' })
    } else if (ev.name === 'action_cancelled' || ev.name === 'action_timed_out') {
      t.steps = t.steps.filter(step => !(step.stepId === ev.data.step_id && ['waiting', 'running'].includes(step.status)))
      t.steps.push({ status: ev.name === 'action_cancelled' ? 'cancelled' : 'timed_out', type: ev.data.action_type, stepId: ev.data.step_id, detail: failText(ev.data.error) })
    } else if (ev.name === 'workflow_failed') {
      recordFailedStep(t, ev)
      finishTestWatch()
    } else if (ev.name === 'error') {
      recordFailedStep(t, ev)
    } else if (ev.name === 'test_assertions_completed') {
      t.assertions = ev.data
    } else if (ev.name.startsWith('run.recovery.')) {
      const step = t.steps.find(step => step.stepId === ev.data.step_id)
      if (step) step.recovery = { groupId: ev.data.recovery_group_id, status: ev.name.endsWith('entered') ? 'running' : ev.name.endsWith('completed') ? 'succeeded' : 'failed' }
    } else if (ev.name === 'run_dropped') {
      const matches = t.runId
        ? ev.data?.run_id === t.runId
        : !!t.ruleId && ev.data?.rule_id === t.ruleId
      if (!matches) continue
      t.outcome = 'dropped'
      t.steps = t.steps.filter(step => !['waiting', 'running'].includes(step.status))
      const reason = typeof ev.data?.reason === 'string' ? ev.data.reason.trim() : ''
      finishTestWatch(reason ? `运行已丢弃：${reason}` : '运行已丢弃')
    } else if (ev.name === 'workflow_completed') {
      t.outcome = ev.data.status
      let note = ''
      if (ev.data.recovered) {
        note = '连接中断期间这次运行已结束，可到运行记录查看结果和完整步骤。'
      } else if (ev.data.status === 'cancelled') {
        note = '测试已停止。'
      } else if (!t.expected && ev.data.status === 'succeeded') {
        note = '这条规则没有动作，测试已验证触发条件。'
      }
      finishTestWatch(note)
    }
  }
}

function finishTestWatch(note = '') {
  const t = testResult.value
  if (!t) return
  if (t.runId && activeManualRun.value?.runId === t.runId) activeManualRun.value = null
  if (t.runId && store.activeManualRun?.runId === t.runId) store.activeManualRun = null
  t.note = note
  t.done = true
  t.cancelling = false
  if (t.timer) { clearTimeout(t.timer); t.timer = null }
}

function closeTestResult() {
  if (testResult.value?.timer) clearTimeout(testResult.value.timer)
  testResult.value = null
}

async function stopTestRun() {
  const t = testResult.value
  if (!t?.runId || t.done || t.cancelling) return
  t.cancelling = true
  try {
    const result = await cancelRun(t.runId)
    if (t.done || testResult.value !== t) return
    if (!result?.ok) {
      t.cancelling = false
      await alertDialog('无法停止测试', result?.error || '这次运行已经结束或不存在')
      return
    }
    t.note = '正在停止；已经开始的动作会在安全位置结束。'
  } catch (error) {
    if (t.done || testResult.value !== t) return
    t.cancelling = false
    await alertDialog('无法停止测试', error.message)
  }
}

async function goLogs() {
  if (activeRule.value) {
    await leaveEditor()
    if (activeRule.value) return
  }
  if (testResult.value?.runId) store.pendingRunId = testResult.value.runId
  closeTestResult()
  automationSection.value = 'runs'
}

watch(() => store.engineEvents.length
  ? store.engineEvents[store.engineEvents.length - 1].seq : 0, processTestEvents)
onUnmounted(() => { if (testResult.value?.timer) clearTimeout(testResult.value.timer) })
watch(draftRule, scheduleDraftHistory, { deep: true, flush: 'sync' })
onUnmounted(() => {
  editorAdminKeyPassword = ''
  if (draftHistoryTimer) commitDraftHistory()
  else persistDraftRecovery()
})

function stepIcon(status) {
  return ({ ok: 'check_circle', fail: 'error', skipped: 'skip_next', waiting: 'hourglass_empty', running: 'play_arrow', cancelled: 'stop_circle', timed_out: 'timer_off' })[status] || 'help'
}
function stepTitle(step) {
  const name = step.type ? (store.schema.actions[step.type]?.name || step.type) : ''
  if (step.status === 'ok') return `${name} 执行成功`
  if (step.status === 'fail') return name ? `${name} 执行失败` : '执行失败'
  if (step.status === 'cancelled') return name ? `${name} 已停止` : '运行已停止'
  if (step.status === 'timed_out') return name ? `${name} 已超时` : '动作已超时'
  if (step.status === 'skipped') return `${name} 被跳过`
  if (step.status === 'waiting') return '等待事件组合'
  if (step.status === 'running') return name ? `${name} 执行中` : '执行中'
  return name ? `${name} 状态未知` : '状态未知'
}
const testSummary = computed(() => {
  const t = testResult.value
  if (!t) return ''
  if (t.note) return t.note
  if (!t.done) return ''
  if (t.steps.some(s => s.status === 'cancelled')) return '测试已停止。'
  if (t.steps.some(s => s.status === 'timed_out')) return '有动作超过允许的运行时间。'
  if (t.outcome === 'recovered') return '原动作失败，补救流程完成；测试已补救。'
  if (t.outcome === 'succeeded' && t.steps.some(s => s.status === 'fail')) return '流程已完成；失败步骤已处理或按设置忽略，请查看步骤详情。'
  if (t.steps.some(s => s.status === 'fail')) return '有步骤执行失败，请查看下方详情。'
  if (t.assertions?.total && t.assertions.passed < t.assertions.total) return `动作已执行，但 ${t.assertions.total - t.assertions.passed} 项检查未通过。`
  if (t.assertions?.total) return `全部 ${t.steps.length} 个动作执行成功，${t.assertions.total} 项检查均通过。`
  return `全部 ${t.steps.length} 个动作执行成功。`
})

const templates = computed(() => automationTemplates.map(template => ({
  ...template,
  availability: templateAvailability(template, store),
})))
async function openCandidateRule(rule) {
  try {
    const approval = await approveRuleBeforeEditing(rule)
    if (!approval?.ok) {
      if (!approval?.cancelled && !approval?.notified) await alertDialog('草稿无法打开', approval?.error || '规则审批失败')
      return
    }
    const targetIndex = store.configData.rules.findIndex(item => item.rule_id === rule.rule_id)
    const editingTarget = targetIndex >= 0 && draftRule.value?.rule_id === rule.rule_id
    if (targetIndex >= 0 && !editingTarget) await openRule(targetIndex)
    if (targetIndex >= 0) {
      if (draftRule.value?.rule_id !== rule.rule_id) return
      const next = ensureRuleBindingIds(validateRuleGraph(clone(rule)))
      normalizeWorkflow(next)
      commitDraftHistory()
      draftRule.value = next
      commitDraftHistory()
    } else {
      await addRule(rule)
    }
    editorAdminKeyPassword = approval.adminKeyPassword || ''
  } catch (error) { await alertDialog('草稿无法打开', error.message || '无法连接后台服务') }
}
async function addTemplate(t) {
  if (!t.availability.available) {
    store.pendingPluginFocus = {
      kind: t.availability.kind,
      id: t.availability.id,
      state: t.availability.state,
      reason: t.availability.reason,
    }
    window.__nmf?.switchPage?.('plugins')
    return
  }
  await openCandidateRule(instantiateTemplate(t))
}
function openQuickCreate(event) {
  quickCreateReturnFocus.value = event?.currentTarget || null
  showQuickCreate.value = true
}
async function closeQuickCreate() {
  showQuickCreate.value = false
  await nextTick()
  quickCreateReturnFocus.value?.focus()
}
async function createQuickAutomation(selection) {
  showQuickCreate.value = false
  await openCandidateRule(createQuickDraft(selection.triggerType, selection.actionType, store.schema))
}
async function createNaturalDraft(draft) {
  await openCandidateRule(draft)
}
async function openTestStep(step) {
  const result = testResult.value
  if (!step?.stepId || result?.ruleIndex === undefined) return
  const ruleIndex = result.ruleIndex
  pendingEditorNodeId.value = `action-${step.stepId}`
  closeTestResult()
  await openRule(ruleIndex)
}

function openPendingRule() {
  if (!store.pendingRuleId) return
  const index = store.configData.rules.findIndex(r => r.rule_id === store.pendingRuleId)
  const stepId = store.pendingStepId
  store.pendingRuleId = ''
  store.pendingStepId = ''
  if (index >= 0) {
    automationSection.value = 'rules'
    pendingEditorNodeId.value = stepId ? `action-${stepId}` : ''
    openRule(index)
  }
}

watch(() => [store.pendingRuleId, store.pendingStepId], openPendingRule)
watch(() => store.pendingAutomationSection, section => {
  if (!['rules', 'runs'].includes(section)) return
  automationSection.value = section
  store.pendingAutomationSection = ''
})

// 页面被缓存后再切回来不会重新挂载，首页留下的跳转请求在这里处理。
function consumePendingNavigation() {
  if (store.pendingAutomationSection) {
    automationSection.value = store.pendingAutomationSection
    store.pendingAutomationSection = ''
  }
  if (store.pendingRuleDraft) {
    const draft = clone(store.pendingRuleDraft)
    store.pendingRuleDraft = null
    addRule(draft)
    return
  }
  if (store.pendingAutomationCreate) {
    store.pendingAutomationCreate = false
    createAutomation()
  }
  openPendingRule()
}
onMounted(() => {
  if (!store.configData.rules) store.configData.rules = []
  consumePendingNavigation()
})
onActivated(consumePendingNavigation)
</script>

<template>
  <div class="rules-view">
  <Transition name="rule-route" mode="out-in">
  <RuleEditor v-if="activeRule" key="editor" :rule="activeRule" :dirty="isDirty"
    :testing="isTestingActiveRule" :folders="availableFolders"
    :change-summary="draftChangeSummary"
    :initial-node-id="pendingEditorNodeId"
    :can-undo="canUndoDraft" :can-redo="canRedoDraft"
    @back="leaveEditor" @delete="deleteActiveRule" @save="doSave(false)" @save-run="doSave(true)"
    @undo="undoDraft" @redo="redoDraft" @ai-draft="createNaturalDraft" />

  <section v-else key="library" class="page active rules-library">
    <div class="page-head">
      <div><h2>自动化</h2><p class="page-subtitle">{{ automationSection === 'rules' ? '创建、测试和管理这台电脑上的自动化。' : '查看每一次自动化的执行过程和结果。' }}</p></div>
      <div v-if="automationSection === 'rules' && !store.configError" class="actions">
        <button class="btn btn-filled" @click="createAutomation"><span class="material-symbols-outlined">add</span>创建自动化</button>
      </div>
    </div>
    <SegmentedTabs v-model="automationSection" class="automation-section-tabs" role="group" label="自动化页面"
      :options="[{ value: 'rules', label: '规则', icon: 'account_tree', count: store.configData.rules.length }, { value: 'runs', label: '运行记录', icon: 'history' }]" />
    <Transition name="automation-section" mode="out-in">
    <div v-if="automationSection === 'rules'" key="rules" class="automation-rules-section">
    <section v-if="store.configError" class="rules-integrity-error" role="alert">
      <h3>规则文件未通过完整性检查</h3>
      <p>{{ store.configError }}</p>
      <p>当前无法读取和保存规则。请到安全与权限页面核对规则文件。</p>
      <button class="btn btn-tonal" @click="openConfigSecurity">查看安全与权限</button>
    </section>
    <section v-if="!store.configError && !store.configData.rules.length && !createPanelVisible" class="automation-welcome">
      <span class="material-symbols-outlined">account_tree</span><h3>从第一条自动化开始</h3><p>选择什么时候开始，再安排接下来要做的事。</p>
      <div class="automation-welcome-path"><span>触发条件</span><span class="material-symbols-outlined">arrow_forward</span><span>执行动作</span><span class="material-symbols-outlined">arrow_forward</span><span>查看结果</span></div>
      <button class="btn btn-tonal" @click="openQuickCreate">选择触发条件和动作</button>
    </section>
    <Transition name="create-panel">
    <section v-if="createPanelVisible" class="automation-create-panel">
      <header class="automation-create-head">
        <div>
          <small>创建自动化</small>
          <h3>从想完成的事开始</h3>
          <p>选择一个常见用途，或者先指定什么时候开始、接着做什么。</p>
        </div>
        <div class="actions">
          <button v-if="store.aiDrafting.enabled" class="btn btn-tonal" @click="createWithAi"><span class="material-symbols-outlined">auto_awesome</span>AI 起草</button>
          <button class="btn btn-text" @click="addRule()"><span class="material-symbols-outlined">edit_note</span>空白规则</button>
          <button class="btn btn-tonal" @click="openQuickCreate"><span class="material-symbols-outlined">account_tree</span>自己搭一个</button>
          <button v-if="store.configData.rules.length" class="icon-btn" aria-label="收起创建区" title="收起创建区" @click="showCreatePanel = false"><span class="material-symbols-outlined" aria-hidden="true">close</span></button>
        </div>
      </header>
      <div class="automation-template-grid stagger">
        <button v-for="t in templates" :key="t.id" class="automation-template" :class="{ unavailable: !t.availability.available }" @click="addTemplate(t)">
          <span class="automation-template-icon material-symbols-outlined">{{ t.icon }}</span>
          <span class="automation-template-copy">
            <b>{{ t.title }}</b>
            <small>{{ t.description }}</small>
            <em :class="{ ready: t.availability.available }"><span class="material-symbols-outlined">{{ t.availability.available ? 'check_circle' : 'extension_off' }}</span>{{ t.availability.reason }}</em>
          </span>
          <span class="material-symbols-outlined automation-template-go">{{ t.availability.available ? 'arrow_forward' : 'extension' }}</span>
        </button>
      </div>
    </section>
    </Transition>
    <div v-if="store.configData.rules.length" class="rules-folders stagger">
      <div class="automation-list-toolbar"><h3 class="automation-list-title">已保存的自动化 <small>{{ matchingRules.length }} / {{ store.configData.rules.length }}</small></h3>
        <label class="automation-search"><span class="material-symbols-outlined" aria-hidden="true">search</span><input v-model="ruleQuery" type="search" aria-label="搜索自动化" placeholder="搜索名称、文件夹或插件"><button v-if="ruleQuery" class="icon-btn" aria-label="清空自动化搜索" @click="ruleQuery = ''"><span class="material-symbols-outlined" aria-hidden="true">close</span></button></label>
      </div>
      <div v-if="!matchingRules.length" class="empty-state"><span class="material-symbols-outlined">search_off</span><h3>没有匹配的自动化</h3><p>试试其他名称、文件夹或插件。</p><button class="btn btn-text" @click="ruleQuery = ''">清空搜索</button></div>
      <section v-for="([folder, entries]) in ruleFolders" :key="folder" class="rules-folder">
        <header><span class="material-symbols-outlined">folder_open</span><b>{{ folder }}</b><small>{{ entries.length }} 条规则</small></header>
        <article v-for="({ rule, index }) in entries" :key="rule.rule_id || rule" class="rule-library-row" @click="openRule(index)">
          <button class="rule-library-row-main" :aria-label="`编辑${rule.name || '未命名规则'}`" @click.stop="openRule(index)"><h3>{{ rule.name || '未命名规则' }}</h3><div class="rule-library-meta"><span><span class="material-symbols-outlined">bolt</span>当：{{ triggerSummary(rule) }}</span><span><span class="material-symbols-outlined">play_circle</span>然后：{{ rule.workflow.nodes.length }} 个图块</span></div></button>
          <div class="rule-library-actions">
            <button class="btn btn-text btn-sm rule-run-btn" :disabled="runningRuleIndex !== null"
              title="真实执行一次这条规则中的动作" @click.stop="runManualRule(index, rule)">
              <CircularProgress v-if="runningRuleIndex === index" />
              <span v-else class="material-symbols-outlined">experiment</span>
              {{ runningRuleIndex === index ? '测试中…' : '测试' }}
            </button>
            <button class="icon-btn icon-btn-danger" :aria-label="`删除${rule.name || '未命名规则'}`" title="删除规则" @click.stop="deleteRule(index)"><span class="material-symbols-outlined" aria-hidden="true">delete</span></button>
          </div>
        </article>
      </section>
    </div>
    </div>
    <LogsView v-else key="runs" embedded initial-tab="runs" :show-tabs="false" />
    </Transition>
    <QuickCreateDialog :open="showQuickCreate" @close="closeQuickCreate" @create="createQuickAutomation" />
  </section>
  </Transition>
  <TestRunDialog :open="!!testPreparation"
    :rule-name="testPreparation?.snapshot?.name"
    :rule="testPreparation?.snapshot"
    :schema="store.schema"
    :saved-values="testPreparation?.savedValues"
    @cancel="cancelTestPreparation" @run="submitTestPreparation" />
  <BaseDialog :open="!!testResult" @close="closeTestResult">
  <div v-if="testResult" class="test-result-dialog">
      <span class="material-symbols-outlined dialog-ico">experiment</span>
      <h3 class="dialog-title">规则测试</h3>
      <p class="dialog-sub">{{ testResult.ruleName }}</p>
      <div class="test-steps">
        <div v-if="!testResult.steps.length && !testResult.done" class="test-step test-step-wait">
          <CircularProgress /><span>已启动执行，等待结果…</span>
        </div>
        <div v-for="(s, i) in testResult.steps" :key="i" class="test-step" :class="'test-step-' + s.status">
          <span class="material-symbols-outlined">{{ stepIcon(s.status) }}</span>
          <div class="test-step-body">
            <b>{{ stepTitle(s) }}</b><p v-if="s.detail">{{ s.detail }}</p>
            <small v-if="s.recovery">{{ s.recovery.status === 'running' ? '正在执行补救' : s.recovery.status === 'succeeded' ? '补救完成' : '补救失败' }} · {{ s.recovery.groupId }}</small>
            <small v-if="s.branch">执行出口 · {{ s.branch }}</small>
            <details v-if="s.evaluatedBranches?.length" class="test-condition-results">
              <summary>条件判断 · {{ s.evaluatedBranches.length }} 个分支</summary>
              <div v-for="(evaluation, evaluationIndex) in s.evaluatedBranches" :key="evaluation.branch_id">
                <p>{{ evaluationIndex ? `ELIF ${evaluationIndex}` : 'IF' }} · {{ evaluation.error ? `判断出错 · ${evaluation.error.code}` : evaluation.result === true ? '成立' : evaluation.result === false ? '不成立' : '未收到判断结果' }} · {{ evaluation.branch_id }}</p>
                <small v-for="(predicate, predicateIndex) in evaluation.predicates" :key="predicateIndex">{{ predicate.op }} · {{ predicate.error ? `判断出错 · ${predicate.error.code}` : predicate.result === true ? '成立' : predicate.result === false ? '不成立' : '未收到判断结果' }} · {{ predicate.node_id || predicate.path }}</small>
              </div>
            </details>
            <div v-if="s.inputSummary?.length || s.outputSummary?.length" class="step-summary-strip test-step-summary">
              <div v-if="s.inputSummary?.length" class="step-summary-side">
                <span class="step-summary-kind"><span class="material-symbols-outlined">login</span>输入</span>
                <span v-for="item in s.inputSummary" :key="item.name" class="step-summary-item" :class="{ redacted: item.redacted }"><b>{{ item.label }}</b><small>{{ item.display }}</small></span>
              </div>
              <span v-if="s.inputSummary?.length && s.outputSummary?.length" class="material-symbols-outlined step-summary-arrow">arrow_forward</span>
              <div v-if="s.outputSummary?.length" class="step-summary-side">
                <span class="step-summary-kind"><span class="material-symbols-outlined">logout</span>输出</span>
                <span v-for="item in s.outputSummary" :key="item.name" class="step-summary-item" :class="{ redacted: item.redacted }"><b>{{ item.label }}</b><small>{{ item.display }}</small></span>
              </div>
            </div>
          </div>
          <button v-if="s.status === 'fail' && s.stepId" class="btn btn-text btn-sm test-step-open" @click="openTestStep(s)">编辑这一步</button>
        </div>
        <div v-for="(assertion, i) in testResult.assertions?.results || []" :key="'assertion-' + i" class="test-step" :class="assertion.passed ? 'test-step-ok' : 'test-step-fail'">
          <span class="material-symbols-outlined">{{ assertion.passed ? 'fact_check' : 'rule' }}</span>
          <div><b>检查项 {{ i + 1 }}{{ assertion.path?.length ? ` · ${assertion.path.join('.')}` : '' }}</b><small>{{ assertion.message }}</small></div>
        </div>
      </div>
      <p v-if="testSummary" class="test-summary"
        :class="!testResult.done ? '' : testResult.outcome !== 'dropped' && !testResult.steps.some(s => ['fail', 'cancelled', 'timed_out'].includes(s.status)) && (!testResult.assertions?.total || testResult.assertions.passed === testResult.assertions.total) ? 'test-summary-ok' : 'test-summary-err'">{{ testSummary }}</p>
      <div class="dialog-actions">
        <button class="btn btn-text" @click="goLogs">
          <span class="material-symbols-outlined">description</span>查看日志
        </button>
        <button v-if="!testResult.done && testResult.runId" class="btn btn-outlined btn-danger" :disabled="testResult.cancelling" @click="stopTestRun">
          <span class="material-symbols-outlined">stop_circle</span>{{ testResult.cancelling ? '正在停止' : '停止测试' }}
        </button>
        <button class="btn btn-filled" @click="closeTestResult">关闭</button>
      </div>
  </div>
  </BaseDialog>
  </div>
</template>

<style scoped>
.test-condition-results { margin-block: 8px; padding: 10px 12px; border: 1px solid var(--md-outline-variant); border-radius: var(--r-sm); background: var(--md-surface-c); }
.test-condition-results summary { cursor: pointer; color: var(--md-on-surface-variant); }
.test-condition-results small { display: block; margin-block: 4px; }
</style>
