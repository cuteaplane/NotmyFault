<script setup>
import { findGraphNode } from '../../lib/workflowGraph'
import { ref, computed, watch, onActivated, onDeactivated, onMounted, onUnmounted, nextTick } from 'vue'
import { listRuns, readLogEntries, readLogFileEntries, listLogFiles } from '../../lib/api'
import { store } from '../../lib/store'
import { snackbar } from '../../lib/notify'
import { confirmDialog } from '../../lib/dialog'
import { buildRunExport } from '../../lib/runExport'

const props = defineProps({
  initialTab: { type: String, default: 'runs' },
  showTabs: { type: Boolean, default: true },
  embedded: { type: Boolean, default: false },
})

const activeTab = ref(props.initialTab)
const runs = ref([])
const entries = ref([])
const logViewer = ref(null)
const logsError = ref('')
const files = ref([])
const currentFile = ref('')
const statusFilter = ref('all')
const timeFilter = ref('all')
const actionFilter = ref('all')
const levelFilter = ref('all')
const searchText = ref('')
const autoRefresh = ref(true)
const expandedRunId = ref('')
let timer = null
let hidden = false
let runsLoading = false
let logsGeneration = 0
const loadingLogFiles = new Map()
let disposed = false
const runsError = ref('')

const isLatest = computed(() => currentFile.value === '')
const levelMeta = {
  ERROR: { label: '错误', cls: 'log-err' },
  WARN: { label: '警告', cls: 'log-warn' },
  INFO: { label: '信息', cls: 'log-info' },
}
const runStatusMeta = {
  queued: { label: '排队中', icon: 'schedule', cls: 'deferred', group: 'pending' },
  running: { label: '运行中', icon: 'progress_activity', cls: 'running', group: 'pending' },
  deferred: { label: '等待重试', icon: 'schedule', cls: 'deferred', group: 'pending' },
  succeeded: { label: '成功', icon: 'check_circle', cls: 'succeeded', group: 'succeeded' },
  recovered: { label: '已补救', icon: 'healing', cls: 'recovered', group: 'recovered' },
  failed: { label: '失败', icon: 'error', cls: 'failed', group: 'failed' },
  timed_out: { label: '已超时', icon: 'timer_off', cls: 'failed', group: 'failed' },
  cancelled: { label: '已停止', icon: 'stop_circle', cls: 'cancelled', group: 'cancelled' },
  dropped: { label: '已丢弃', icon: 'block', cls: 'cancelled', group: 'cancelled' },
}
const unknownRunMeta = { label: '未知状态', icon: 'help', cls: 'unknown', group: null }

const levelCounts = computed(() => {
  const counts = { ERROR: 0, WARN: 0, INFO: 0 }
  entries.value.forEach(entry => {
    if (counts[entry.level] !== undefined) counts[entry.level]++
  })
  return counts
})

const runCounts = computed(() => {
  const counts = { succeeded: 0, recovered: 0, failed: 0, cancelled: 0, pending: 0 }
  runs.value.forEach(run => {
    const group = runMeta(run.status).group
    if (counts[group] !== undefined) counts[group]++
  })
  return counts
})

const actionOptions = computed(() => [...new Set(
  runs.value.flatMap(run => (run.steps || []).map(step => step.action_type).filter(Boolean)),
)].sort((left, right) => actionName(left).localeCompare(actionName(right), 'zh-CN')))

const hasRunFilters = computed(() => statusFilter.value !== 'all'
  || timeFilter.value !== 'all'
  || actionFilter.value !== 'all'
  || searchText.value.trim() !== '')

const filteredRuns = computed(() => {
  const keyword = searchText.value.trim().toLowerCase()
  const rangeSeconds = { '24h': 86400, '7d': 604800, '30d': 2592000 }[timeFilter.value] || 0
  const cutoff = rangeSeconds ? Date.now() / 1000 - rangeSeconds : 0
  return runs.value.filter(run => {
    if (statusFilter.value !== 'all' && runMeta(run.status).group !== statusFilter.value) return false
    if (cutoff && Number(run.started_at || 0) < cutoff) return false
    if (actionFilter.value !== 'all'
      && !(run.steps || []).some(step => step.action_type === actionFilter.value)) return false
    if (!keyword) return true
    return [
      run.rule_name,
      run.event_type,
      triggerName(run.event_type),
      run.run_id,
      ...(run.steps || []).flatMap(step => [step.action_type, actionName(step.action_type)]),
    ]
      .some(value => String(value || '').toLowerCase().includes(keyword))
  })
})

const filteredEntries = computed(() => {
  const keyword = searchText.value.trim().toLowerCase()
  return entries.value.filter(entry => {
    if (levelFilter.value !== 'all' && entry.level !== levelFilter.value) return false
    return !keyword || String(entry.text || '').toLowerCase().includes(keyword)
  })
})

function runMeta(status) {
  return Object.hasOwn(runStatusMeta, status) ? runStatusMeta[status] : unknownRunMeta
}

function actionName(type) {
  return store.schema.actions?.[type]?.name || type || '未知动作'
}

function triggerName(type) {
  if (type === 'manual') return '手动运行'
  return store.schema.triggers?.[type]?.name || type || '未知触发方式'
}

function matchingRule(run) {
  const rules = store.configData.rules || []
  return rules.find(rule => run.rule_id && rule.rule_id === run.rule_id)
}

function runScope(run) {
  if (!run.start_step_id && !run.end_step_id) return ''
  const rule = matchingRule(run)
  const label = identity => {
    const node = findGraphNode(rule || {}, identity)?.action
    return node?.name || (node ? actionName(node.type) : identity)
  }
  return `局部测试 · ${run.start_step_id ? label(run.start_step_id) : '流程入口'} → ${run.end_step_id ? label(run.end_step_id) : '流程结束'}`
}

function stepNumber(run, step, fallback) {
  return fallback
}

function stepContext(run, step) {
  const rule = matchingRule(run)
  const found = rule && findGraphNode(rule, step.step_id)
  if (!found) return { kind: 'action', label: '' }
  const recovery = rule.workflow.edges.find(edge => edge.channel === 'control' && edge.port === 'failure' && found.trail.some(parent => parent.action.binding_id === edge.target))
  if (recovery) {
    const owner = findGraphNode(rule, recovery.source)?.action
    return { kind: 'failure', label: `“${owner?.name || actionName(owner?.type)}”的补救流程` }
  }
  return { kind: 'action', label: found.trail.map(parent => parent.action.name || (parent.action.type === 'action_group' ? '动作组' : '事件组')).join(' → ') }
}

function recoveryText(recovery) {
  return ({ running: '正在执行补救', succeeded: '补救完成', failed: '补救失败' })[recovery.status] || '补救状态未知'
}

function ifBranchLabel(branch, run, step) {
  if (run && step) { const node = findGraphNode(matchingRule(run) || {}, step.step_id)?.action; const index = node?.branches?.findIndex(item => item.id === branch); if (index >= 0) return node.branches[index].label || (node.branches[index].else ? 'ELSE' : index ? `ELIF ${index}` : 'IF') }
  return branch || ''
}

function evaluationResult(value) {
  if (value.error) return `判断出错 · ${value.error.code || '未知错误'}`
  return value.result === true ? '成立' : value.result === false ? '不成立' : '未收到判断结果'
}

function formatTime(timestamp) {
  if (!timestamp) return '时间未知'
  const date = new Date(timestamp * 1000)
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
  }).format(date)
}

function formatMtime(mtime) {
  if (!mtime) return ''
  const date = new Date(mtime * 1000)
  const pad = number => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function formatDuration(milliseconds) {
  if (milliseconds === null || milliseconds === undefined) return '尚未完成'
  if (milliseconds < 1000) return `${milliseconds} 毫秒`
  if (milliseconds < 60000) return `${(milliseconds / 1000).toFixed(milliseconds < 10000 ? 1 : 0)} 秒`
  return `${Math.floor(Math.round(milliseconds / 1000) / 60)} 分 ${Math.round(milliseconds / 1000) % 60} 秒`
}

function errorText(error) {
  if (!error) return ''
  if (typeof error === 'string') return error.trim().split('\n').at(-1)
  return error.message || error.code || JSON.stringify(error)
}

function toggleRun(runId) {
  expandedRunId.value = expandedRunId.value === runId ? '' : runId
}

function jumpToRule(run) {
  store.pendingRuleId = run.rule_id || ''
  store.pendingStepId = ''
  window.__nmf?.switchPage?.('rules')
}

function jumpToStep(run, step) {
  store.pendingRuleId = run.rule_id || ''
  store.pendingStepId = step.step_id || ''
  window.__nmf?.switchPage?.('rules')
}

function isNearBottom() {
  const element = logViewer.value
  if (!element) return true
  return element.scrollTop + element.clientHeight >= element.scrollHeight - 48
}

function scrollToEnd() {
  const element = logViewer.value
  if (element) element.scrollTop = element.scrollHeight
}

async function loadFiles() {
  try {
    const list = await listLogFiles()
    files.value = Array.isArray(list) ? list.slice(1) : []
  } catch (error) { logsError.value = error.message }
}

async function refreshRuns() {
  if (runsLoading || disposed) return
  runsLoading = true
  try {
    const result = await listRuns(200)
    if (disposed) return
    runs.value = result
    runsError.value = ''
  } catch (error) {
    if (!disposed) runsError.value = error.message
  } finally {
    runsLoading = false
  }
}

async function refreshLogs() {
  const file = currentFile.value
  if (disposed) return
  const generation = ++logsGeneration
  let request = loadingLogFiles.get(file)
  if (!request) {
    request = Promise.resolve().then(() => file === ''
      ? readLogEntries(600)
      : readLogFileEntries(file, 600))
    loadingLogFiles.set(file, request)
    request.finally(() => {
      if (loadingLogFiles.get(file) === request) loadingLogFiles.delete(file)
    }).catch(() => {})
  }
  try {
    const nearBottom = isNearBottom()
    const list = await request
    if (disposed || generation !== logsGeneration || file !== currentFile.value) return
    entries.value = Array.isArray(list) ? list : []
    logsError.value = ''
    await nextTick()
    if (nearBottom) scrollToEnd()
  } catch (error) {
    if (!disposed && generation === logsGeneration) logsError.value = error.message
  }
}

async function refresh() {
  if (activeTab.value === 'runs') await refreshRuns()
  else await refreshLogs()
}

async function copyLog() {
  try {
    const text = filteredEntries.value
      .map(entry => `[${entry.ts || ''}] [${entry.level || 'INFO'}] ${entry.text || ''}`)
      .join('\n')
    await navigator.clipboard.writeText(text)
    snackbar(`已复制当前筛选的 ${filteredEntries.value.length} 条日志`)
  } catch (error) {
    snackbar('复制失败：' + error.message)
  }
}

function clearRunFilters() {
  statusFilter.value = 'all'
  timeFilter.value = 'all'
  actionFilter.value = 'all'
  searchText.value = ''
}

function exportFileName(date) {
  const pad = value => String(value).padStart(2, '0')
  return `NotmyFault-run-diagnostics-${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}.json`
}

async function exportRuns() {
  const count = filteredRuns.value.length
  if (!count) return
  const confirmed = await confirmDialog(
    `导出这 ${count} 条运行记录？`,
    '文件包含规则名、触发方式、步骤状态、耗时和已脱敏的输入输出摘要；不包含触发输入、动作参数、动作返回值或测试期望值。',
    '导出 JSON',
  )
  if (!confirmed) return
  try {
    const now = new Date()
    const data = buildRunExport(filteredRuns.value, {
      status: statusFilter.value,
      timeRange: timeFilter.value,
      actionType: actionFilter.value,
      search: searchText.value.trim(),
    }, now)
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json;charset=utf-8' })
    const url = window.URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = exportFileName(now)
    document.body.appendChild(link)
    link.click()
    link.remove()
    window.URL.revokeObjectURL(url)
    snackbar(`已导出 ${count} 条脱敏运行记录`)
  } catch (error) {
    snackbar('导出失败：' + error.message)
  }
}

function onFileChange() {
  levelFilter.value = 'all'
  refreshLogs()
}

function syncTimer() {
  const shouldRefresh = autoRefresh.value && (activeTab.value === 'runs' || isLatest.value)
  if (shouldRefresh && !timer && !hidden) timer = setInterval(refresh, 3000)
  else if (!shouldRefresh && timer) {
    clearInterval(timer)
    timer = null
  }
}

watch([autoRefresh, isLatest, activeTab], syncTimer)
watch(activeTab, () => {
  searchText.value = ''
  refresh()
})
watch(() => store.refreshSignal, () => {
  if (activeTab.value === 'runs') refreshRuns()
})

onMounted(async () => {
  await loadFiles()
  await refresh()
  if (store.pendingRunId) {
    expandedRunId.value = store.pendingRunId
    store.pendingRunId = ''
  }
  syncTimer()
})
onDeactivated(() => {
  hidden = true
  if (timer) clearInterval(timer)
  timer = null
})
onActivated(() => {
  if (!hidden) return
  hidden = false
  if (store.pendingRunId) {
    expandedRunId.value = store.pendingRunId
    store.pendingRunId = ''
  }
  refresh()
  syncTimer()
})
onUnmounted(() => {
  disposed = true
  if (timer) clearInterval(timer)
})
</script>

<template>
  <section class="page active run-center-page" :class="{ 'run-center-embedded': embedded }">
    <div class="page-head" :class="{ 'run-center-embedded-head': embedded }">
      <div>
        <h2 v-if="!embedded">运行与日志</h2>
      </div>
      <div class="actions">
        <label class="check-row"><input type="checkbox" v-model="autoRefresh">自动刷新</label>
        <button v-if="activeTab === 'logs'" class="btn btn-outlined" @click="copyLog">
          <span class="material-symbols-outlined">content_copy</span>复制筛选结果
        </button>
        <button class="btn btn-outlined" @click="refresh">
          <span class="material-symbols-outlined">refresh</span>刷新
        </button>
      </div>
    </div>

    <SegmentedTabs v-if="showTabs" v-model="activeTab" class="run-center-tabs" label="运行记录和原始日志"
      :options="[{ value: 'runs', label: '运行记录' }, { value: 'logs', label: '原始日志' }]" />

    <template v-if="activeTab === 'runs'">
      <p v-if="runsError" class="danger-text" role="status">{{ runsError }}，可刷新重试。</p>
      <div class="run-summary-grid stagger">
        <button class="run-summary-card" :class="{ active: statusFilter === 'all' }" :aria-pressed="statusFilter === 'all'" @click="statusFilter = 'all'">
          <span>最近运行</span><strong>{{ runs.length }}</strong>
        </button>
        <button class="run-summary-card succeeded" :class="{ active: statusFilter === 'succeeded' }" :aria-pressed="statusFilter === 'succeeded'" @click="statusFilter = 'succeeded'">
          <span>成功</span><strong>{{ runCounts.succeeded }}</strong>
        </button>
        <button class="run-summary-card recovered" :class="{ active: statusFilter === 'recovered' }" :aria-pressed="statusFilter === 'recovered'" @click="statusFilter = 'recovered'">
          <span>已补救</span><strong>{{ runCounts.recovered }}</strong>
        </button>
        <button class="run-summary-card failed" :class="{ active: statusFilter === 'failed' }" :aria-pressed="statusFilter === 'failed'" @click="statusFilter = 'failed'">
          <span>失败</span><strong>{{ runCounts.failed }}</strong>
        </button>
        <button class="run-summary-card cancelled" :class="{ active: statusFilter === 'cancelled' }" :aria-pressed="statusFilter === 'cancelled'" @click="statusFilter = 'cancelled'">
          <span>已停止</span><strong>{{ runCounts.cancelled }}</strong>
        </button>
        <button class="run-summary-card pending" :class="{ active: statusFilter === 'pending' }" :aria-pressed="statusFilter === 'pending'" @click="statusFilter = 'pending'">
          <span>进行中</span><strong>{{ runCounts.pending }}</strong>
        </button>
      </div>

      <div class="run-filter-panel">
        <div class="run-filter-sentence">
          <span>查看</span>
          <select v-model="timeFilter" class="select run-time-filter" aria-label="运行时间范围">
            <option value="all">所有时间</option>
            <option value="24h">最近 24 小时</option>
            <option value="7d">最近 7 天</option>
            <option value="30d">最近 30 天</option>
          </select>
          <span>包含</span>
          <select v-model="actionFilter" class="select run-action-filter" aria-label="运行包含的动作">
            <option value="all">任何动作</option>
            <option v-for="type in actionOptions" :key="type" :value="type">{{ actionName(type) }}</option>
          </select>
          <span>的运行</span>
        </div>
        <div class="run-filter-tools">
          <div class="log-search-wrap run-search-wrap">
            <span class="material-symbols-outlined">search</span>
            <input v-model="searchText" type="search" class="text-field log-search" aria-label="搜索运行记录" placeholder="搜索自动化、触发方式或动作">
          </div>
          <button class="btn btn-outlined run-export-btn" :disabled="!filteredRuns.length" @click="exportRuns">
            <span class="material-symbols-outlined">download</span>导出这些记录
          </button>
        </div>
        <div class="run-filter-result">
          <span class="run-filter-note">显示 {{ filteredRuns.length }} 条</span>
          <button v-if="hasRunFilters" class="btn btn-text btn-sm" @click="clearRunFilters">清除筛选</button>
        </div>
      </div>

      <div v-if="!filteredRuns.length" class="empty-state run-empty">
        <span class="material-symbols-outlined">history</span>
        <h3>{{ runs.length ? '没有符合条件的运行' : '还没有运行记录' }}</h3>
        <p>{{ runs.length ? '换一个筛选条件或搜索词。' : '规则首次运行后，结果和每一步耗时会显示在这里。' }}</p>
      </div>

      <div v-else class="run-list stagger">
        <article v-for="run in filteredRuns" :key="run.run_id" class="run-card" :class="runMeta(run.status).cls">
          <button class="run-card-main" @click="toggleRun(run.run_id)" :aria-expanded="expandedRunId === run.run_id">
            <span class="run-status-icon material-symbols-outlined">{{ runMeta(run.status).icon }}</span>
            <span class="run-card-copy">
              <span class="run-card-title">{{ run.rule_name }}</span>
              <span class="run-card-meta">{{ triggerName(run.event_type) }} · {{ formatTime(run.started_at) }} · {{ formatDuration(run.duration_ms) }}</span>
              <span v-if="runScope(run)" class="run-scope-label">{{ runScope(run) }}</span>
            </span>
            <span class="run-status-label">{{ runMeta(run.status).label }}</span>
            <span class="material-symbols-outlined run-expand">expand_more</span>
          </button>

          <Transition name="run-details">
          <div v-if="expandedRunId === run.run_id" class="run-details">
            <div v-if="run.status === 'deferred'" class="run-message deferred">
              <span class="material-symbols-outlined">schedule</span>
              {{ run.deferred_reason || '前置条件尚未满足' }}
              <span v-if="run.retry_after_seconds">，约 {{ run.retry_after_seconds }} 秒后重试</span>
            </div>
            <div v-if="run.status === 'cancelled'" class="run-message cancelled">
              <span class="material-symbols-outlined">stop_circle</span>这次运行已由用户停止
            </div>
            <div v-if="run.error" class="run-message failed">
              <span class="material-symbols-outlined">error</span>{{ errorText(run.error) }}
            </div>
            <div v-if="run.assertions_total" class="run-message" :class="run.assertions_passed === run.assertions_total ? 'assertion-ok' : 'failed'">
              <span class="material-symbols-outlined">fact_check</span>
              结果检查 {{ run.assertions_passed }} / {{ run.assertions_total }} 通过
            </div>

            <div class="run-step-list">
              <div class="run-step succeeded run-timeline-fixed">
                <span class="run-step-index"><span class="material-symbols-outlined">bolt</span></span>
                <span class="run-step-copy"><strong>触发</strong><small>{{ triggerName(run.event_type) }}</small></span>
                <span class="run-step-actions"><span class="material-symbols-outlined run-step-state">check</span></span>
              </div>
              <div v-for="(step, index) in run.steps" :key="step.step_id" class="run-step" :class="step.status">
                <span class="run-step-index">{{ stepNumber(run, step, index + 1) }}</span>
                <span class="run-step-copy">
                  <strong>{{ actionName(step.action_type) }}</strong>
                  <small v-if="step.recovery">{{ recoveryText(step.recovery) }}<span v-if="step.recovery.error"> · {{ errorText(step.recovery.error) }}</span><button class="icon-btn" title="定位补救动作组" @click="jumpToStep(run, { step_id: step.recovery.group_id })"><span class="material-symbols-outlined">open_in_new</span></button></small>
                  <small v-if="stepContext(run, step).kind === 'failure'">失败处理 · {{ stepContext(run, step).label }}</small>
                  <small v-if="step.status === 'waiting'">{{ step.reason || '等待事件组合' }}</small><small v-else-if="step.status === 'running'">正在执行</small><small v-else-if="step.status === 'skipped'">{{ step.reason || '已跳过' }}</small>
                  <small v-else-if="step.status === 'failed'">{{ errorText(step.error) || '执行失败' }}</small>
                  <small v-else-if="step.status === 'cancelled'">已安全停止</small>
                  <small v-else-if="step.status === 'timed_out'">超过允许的运行时间</small>
                  <small v-else>{{ formatDuration(step.duration_ms) }}<template v-if="step.attempt > 1"> · 共尝试 {{ step.attempt }} 次</template></small>
                  <small v-if="stepContext(run, step).label && stepContext(run, step).kind !== 'failure'">{{ stepContext(run, step).label }}</small>
                  <small v-if="ifBranchLabel(step.branch, run, step)">执行分支 · {{ ifBranchLabel(step.branch, run, step) }}</small>
                  <details v-if="step.evaluated_branches?.length" class="run-condition-results">
                    <summary>条件判断 · {{ step.evaluated_branches.length }} 个分支</summary>
                    <div v-for="(evaluation, evaluationIndex) in step.evaluated_branches" :key="evaluation.branch_id" class="run-condition-branch">
                      <small><b>{{ evaluationIndex ? `ELIF ${evaluationIndex}` : 'IF' }}</b> · {{ evaluationResult(evaluation) }}</small>
                      <code class="run-step-binding">{{ evaluation.branch_id }}</code>
                      <small v-for="(predicate, predicateIndex) in evaluation.predicates" :key="predicateIndex" class="run-condition-predicate">
                        {{ predicate.op }} · {{ evaluationResult(predicate) }}
                        <code class="run-step-binding">{{ predicate.node_id || predicate.path }}</code>
                      </small>
                    </div>
                  </details>
                  <code class="run-step-binding">{{ step.step_id }}</code>
                  <div v-if="step.input_summary?.length || step.output_summary?.length" class="step-summary-strip run-step-summary">
                    <div v-if="step.input_summary?.length" class="step-summary-side">
                      <span class="step-summary-kind"><span class="material-symbols-outlined">login</span>输入</span>
                      <span v-for="item in step.input_summary" :key="item.name" class="step-summary-item" :class="{ redacted: item.redacted }"><b>{{ item.label }}</b><small>{{ item.display }}</small></span>
                    </div>
                    <span v-if="step.input_summary?.length && step.output_summary?.length" class="material-symbols-outlined step-summary-arrow">arrow_forward</span>
                    <div v-if="step.output_summary?.length" class="step-summary-side">
                      <span class="step-summary-kind"><span class="material-symbols-outlined">logout</span>输出</span>
                      <span v-for="item in step.output_summary" :key="item.name" class="step-summary-item" :class="{ redacted: item.redacted }"><b>{{ item.label }}</b><small>{{ item.display }}</small></span>
                    </div>
                  </div>
                </span>
                <span class="run-step-actions">
                  <span class="material-symbols-outlined run-step-state">{{ step.status === 'waiting' ? 'hourglass_empty' : step.status === 'running' ? 'pending' : step.status === 'succeeded' ? 'check' : step.status === 'skipped' ? 'skip_next' : step.status === 'cancelled' ? 'stop' : step.status === 'timed_out' ? 'timer_off' : 'close' }}</span>
                  <button v-if="step.status === 'failed'" class="btn btn-text btn-sm run-step-open" @click="jumpToStep(run, step)">编辑这一步</button>
                </span>
              </div>
              <div v-if="!run.steps.length" class="run-no-steps">{{ run.action_count ? '尚未收到动作结果' : '这条规则没有动作' }}</div>
              <div class="run-step run-timeline-fixed" :class="run.status">
                <span class="run-step-index"><span class="material-symbols-outlined">flag</span></span>
                <span class="run-step-copy">
                  <strong>本次运行</strong>
                  <small>{{ runMeta(run.status).label }} · {{ formatDuration(run.duration_ms) }}</small>
                </span>
                <span class="run-step-actions"><span class="material-symbols-outlined run-step-state">{{ runMeta(run.status).icon }}</span></span>
              </div>
            </div>

            <div v-if="run.assertion_results?.length" class="run-assertion-list">
              <div v-for="(assertion, index) in run.assertion_results" :key="`${assertion.step_id}-${index}`" class="run-assertion" :class="{ passed: assertion.passed }">
                <span class="material-symbols-outlined">{{ assertion.passed ? 'check_circle' : 'cancel' }}</span>
                <span><strong>检查项 {{ index + 1 }}{{ assertion.path?.length ? ` · ${assertion.path.join('.')}` : '' }}</strong><small>{{ assertion.message }}</small></span>
              </div>
            </div>

            <div class="run-card-actions">
              <button class="btn btn-text" @click="jumpToRule(run)"><span class="material-symbols-outlined">edit</span>打开自动化</button>
              <button class="btn btn-text" disabled title="运行记录不保存触发输入"><span class="material-symbols-outlined">replay</span>重新运行</button>
              <code>{{ run.run_id }}</code>
            </div>
          </div>
          </Transition>
        </article>
      </div>
    </template>

    <template v-else>
      <div class="log-toolbar">
        <select v-model="currentFile" class="select log-file-select" @change="onFileChange">
          <option value="">最新日志</option>
          <option v-for="file in files" :key="file.name" :value="file.name">{{ file.name }} · {{ formatMtime(file.mtime) }} · {{ file.lines }} 行</option>
        </select>
        <div class="log-chips">
          <button class="log-chip" :class="{ active: levelFilter === 'all' }" @click="levelFilter = 'all'">全部 {{ entries.length }}</button>
          <button class="log-chip log-chip-err" :class="{ active: levelFilter === 'ERROR' }" @click="levelFilter = 'ERROR'">错误 {{ levelCounts.ERROR }}</button>
          <button class="log-chip log-chip-warn" :class="{ active: levelFilter === 'WARN' }" @click="levelFilter = 'WARN'">警告 {{ levelCounts.WARN }}</button>
          <button class="log-chip log-chip-info" :class="{ active: levelFilter === 'INFO' }" @click="levelFilter = 'INFO'">信息 {{ levelCounts.INFO }}</button>
        </div>
        <div class="log-search-wrap">
          <span class="material-symbols-outlined">search</span>
          <input v-model="searchText" type="text" class="text-field log-search" aria-label="搜索日志内容" placeholder="搜索日志内容">
        </div>
      </div>

      <p v-if="logsError" class="danger-text" role="alert">{{ logsError }}</p>
      <div v-if="!filteredEntries.length" class="log-viewer log-empty">
        {{ entries.length ? '没有符合筛选条件的日志' : '（日志为空）' }}
      </div>
      <div v-else class="log-viewer log-entries" ref="logViewer">
        <div v-for="(entry, index) in filteredEntries" :key="index" class="log-line" :class="levelMeta[entry.level]?.cls || 'log-info'" :title="entry.data ? JSON.stringify(entry.data) : ''">
          <span class="log-ts">{{ entry.ts }}</span>
          <span class="log-badge">{{ levelMeta[entry.level]?.label || entry.level || '信息' }}</span>
          <span class="log-text">{{ entry.text }}</span>
        </div>
      </div>
      <p v-if="!isLatest" class="log-hint">正在查看历史日志，自动刷新已停用。选择“最新日志”返回实时视图。</p>
    </template>
  </section>
</template>

<style scoped>
.run-condition-results { margin-block: 8px; padding: 10px 12px; border: 1px solid var(--md-outline-variant); border-radius: 12px; background: var(--md-surface-c); }
.run-condition-results summary { cursor: pointer; color: var(--md-on-surface-variant); font-size: 12px; }
.run-condition-results summary:focus-visible { outline: 2px solid var(--md-primary); outline-offset: 4px; }
.run-condition-branch { padding-block: 8px; }
.run-condition-branch + .run-condition-branch { border-top: 1px solid var(--md-outline-variant); }
.run-condition-predicate { display: block; margin: 6px 0 0 12px; }
.run-condition-predicate code { display: block; }
</style>
