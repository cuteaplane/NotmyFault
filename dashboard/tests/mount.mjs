// Dashboard 挂载冒烟测试：在 jsdom 中加载构建产物，验证应用挂载与渲染。
// 运行：npm test
import { JSDOM } from 'jsdom'
import fs from 'fs'
import path from 'path'
import { pathToFileURL } from 'url'
import { buildRunExport } from '../src/lib/runExport.js'
import { aiProviderIdFor } from '../src/lib/providers.js'
import { templateAvailability } from '../src/lib/automationTemplates.js'
import { getAIDraftingSetting, getConfigSecurityStatus, streamRuleDraftWithAI } from '../src/lib/api.js'
import { computeChangeSet, summarizeRuleChanges } from '../src/lib/ruleDiff.js'
import { ensureParams, validateRuleGraph } from '../src/lib/utils.js'
import { actionOutputDefs, bindingSourceFor, buildNodeDataPorts, collectReferences, parameterAllowsBinding } from '../src/lib/bindings.js'
import { getGraphTriggers, walkGraphActions, copyGraphNode } from '../src/lib/workflowGraph.js'
import { compatibleTypes, formatTypedInput, isOpaqueValue, parseTypedInput, typeAtPath } from '../src/lib/valueTypes.js'
import { ORIGIN_RULES } from '../src/lib/origin.js'
import { formatParamValue } from '../src/lib/rulePresentation.js'

import { sequentialRule, ruleWith, wire, eventGroup, trigger } from './canvas-fixtures.mjs'

const sensitiveParamHidden = formatParamValue('hunter2', { name: 'password', sensitive: true }) === '已设置'
  && formatParamValue('hunter2', { name: 'password', type: 'string' }) === 'hunter2'
console.log((sensitiveParamHidden ? 'PASS' : 'FAIL') + ' - sensitive parameters are hidden on canvas cards')
if (!sensitiveParamHidden) process.exitCode = 1

function ruleActions(rule) {
  if (!rule?.workflow) return []
  const actions = []; walkGraphActions(rule.workflow, action => actions.push(action)); return actions
}
async function canvasOperation(node, label) {
  node?.querySelector('.node-context-button')?.click()
  await pause(20)
  ;[...document.querySelectorAll('.canvas-context-menu button')].find(button => button.textContent.includes(label))?.click()
  await pause(30)
}

const bindingPolicyMeta = {
  params:[
    { name:'operation', type:'select' },
    { name:'source', type:'string' },
    { name:'destination', type:'string' },
  ],
  security:{ literal_only_params:['operation', 'destination'] },
}
const bindingPolicyNode = buildNodeDataPorts(
  { kind:'action', source:{ type:'file_operation' } },
  { triggers:{}, actions:{ file_operation:bindingPolicyMeta } },
)
const bindingPolicyOk = parameterAllowsBinding(bindingPolicyMeta, 'source')
  && !parameterAllowsBinding(bindingPolicyMeta, 'destination')
  && bindingPolicyNode.dataInputs.map(port => port.name).join('|') === 'source'
console.log((bindingPolicyOk?'PASS':'FAIL')+' - literal-only parameters stay out of graph binding ports')
if (!bindingPolicyOk) process.exitCode = 1

const originRulesUseWorkflow = ORIGIN_RULES.length === 6 && ORIGIN_RULES.every(rule => {
  try {
    validateRuleGraph(rule)
    return !Object.hasOwn(rule, 'condition')
      && !Object.hasOwn(rule, 'actions')
      && rule.workflow.nodes.filter(node => node.type === 'trigger').length === 1
      && rule.workflow.edges.length === 2
  } catch { return false }
})
console.log((originRulesUseWorkflow?'PASS':'FAIL')+' - origin rules use valid workflow graphs')
if (!originRulesUseWorkflow) process.exitCode = 1

const copiedGroup = { type:'action_group', binding_id:'a_branch01', exports:{} }
const copiedQuery = { type:'query', binding_id:'a_query001', parent:copiedGroup.binding_id, params:{} }
const copiedNotify = { type:'notify', binding_id:'a_notify01', parent:copiedGroup.binding_id, params:{ message:{ $ref:{ scope:'step', node:'a_query001', path:['text'] } } } }
const copiedBranch = copyGraphNode(copiedGroup, { nodes:[copiedGroup, copiedQuery, copiedNotify], edges:[wire(copiedQuery, copiedNotify)] })
const copiedBranchOk = copiedBranch._copyNodes[0].binding_id !== copiedQuery.binding_id
  && copiedBranch._copyNodes[1].params.message.$ref.node === copiedBranch._copyNodes[0].binding_id
console.log((copiedBranchOk?'PASS':'FAIL')+' - copying a group keeps its internal data references')
if (!copiedBranchOk) process.exitCode = 1

const distDir = process.env.DASHBOARD_DIST_DIR || 'dist'
const dom = new JSDOM('<!DOCTYPE html><html><head></head><body><div id="app"></div></body></html>', {
  url: 'http://127.0.0.1:19199/', pretendToBeVisual: true,
})
const { window } = dom

// API 和 SSE 替身供挂载测试使用。
const bridgeCalls = []
const windowStateCalls = []
let savedRulesPayload = null
let requireAdminRulePassword = false
const adminRulePasswordAttempts = []
const saveConfigCalls = []
let nextRuleValidation = null
let requireEarlyApproval = false
const earlyApprovalAttempts = []
const aiDraftCalls = []
const pluginInstallForms = []
let failNextPluginInstall = false
let failNextExtensionClose = false
let delayHistoricalLogReads = false
const pendingHistoricalLogReads = []
let mockAiDraftResultType = 'assistant_message'
let mockAiDraftDelay = 0
let mockAiDraftError = ''
let mockAiStreamMode = 'normal'
let mockEngineRunning = true
let mockEngineState = 'running'
let mockPluginListRuntime = null
let mockPluginListExtraActions = null
let mockPluginListFail = false
let engineStatusReads = 0
let configReads = 0
let slowStopPolls = 0
let simulateSlowStop = false
let launchCalls = 0
let mockAdminAuthorization = 'per_execution'
let mockAdminRuleVerification = true
let mockAiDrafting = { enabled: false, endpoint_url: '', model: '', api_format: 'chat_completions' }
let mockConfigSecurity = { status:'ok', reason:'', summary:null }
let failConfigSecurityRead = false
let failAIDraftingRead = false
let mockAiApiKeyStatus = 'none'
let mockBluetoothInstalled = false
let mockResidentOnClose = true
let mockPlatformService = { supported:false }
let requestPlatformInstallation = null
let mockDashboardSettingsSaveFail = false
let exportedRunBlob = null
let exportedRunFileName = ''
const exportedFileNames = []
const textEncoder = new TextEncoder()
let engineEventController = null
let engineEventControllerClosed = true
let engineConnections = 0
let engineRequestHeaders = null
let recoveredRun = null
let additionalRuns = []
let completeManualRunBeforeResponse = false

function pause(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

async function waitFor(selector, timeout = 1000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const element = typeof selector === 'function' ? selector() : window.document.querySelector(selector)
    if (element) return element
    await pause(10)
  }
  return null
}

function sseFrame(type, data) {
  return `event: ${type}\ndata: ${JSON.stringify(data)}\n\n`
}

function sseResponse(chunks) {
  let index = 0
  return {
    ok: true,
    status: 200,
    body: new ReadableStream({
      pull(controller) {
        if (index >= chunks.length) {
          controller.close()
          return
        }
        const chunk = chunks[index++]
        controller.enqueue(chunk instanceof Uint8Array ? chunk : textEncoder.encode(chunk))
      },
    }),
  }
}

function mockAiDraftResult() {
  if (mockAiDraftResultType === 'assistant_message') {
    return {
      ok:true, source:'ai', result_type:'assistant_message',
      message:'已检查的最终文案不应覆盖流式内容。',
    }
  }
  if (mockAiDraftResultType === 'existing_rule_draft') {
    return {
      ok:true, source:'ai', result_type:'rule_draft',
      draft:sequentialRule([{ type:'notify', params:{ title:'NotmyFault', message:'AI 更新已有规则' } }], {
        rule_id:'r_mount001', name:'AI 更新已有规则', folder:'测试',
      }),
      validation:{ valid:true, issues:[] },
    }
  }
  return {
    ok:true, source:'ai', result_type:'rule_draft',
    draft:sequentialRule([{ type:'notify', params:{ title:'NotmyFault', message:'AI 生成的提醒', secret:'ai-preview-secret' } }], { name:'AI 候选草稿', folder:'未分类' }),
    validation:{ valid:true, issues:[] },
  }
}

function mockAiStreamResponse() {
  if (mockAiDraftError) {
    return sseResponse([
      sseFrame('status', { status:'started' }),
      sseFrame('error', { code:'ai_provider_failed', error:mockAiDraftError }),
      sseFrame('done', { status:'done' }),
    ])
  }
  const result = mockAiDraftResult()
  const text = result.result_type === 'assistant_message'
    ? '**请补充**提醒的具体内容。'
    : result.result_type === 'rule_draft'
      ? '正在整理规则草稿。'
      : '正在整理结果。'
  const events = [
    ': keepalive\n\n',
    sseFrame('status', { status:'started' }),
    sseFrame('reasoning', { delta:'正在检查可用条件。' }),
    sseFrame('text', { delta:text }),
  ]
  if (result.result_type !== 'assistant_message') {
    events.push(
      sseFrame('progress', { phase:'drafting', received:64 }),
      sseFrame('progress', { phase:'validating', received:0 }),
    )
  }
  events.push(sseFrame('result', result), sseFrame('done', { status:'done' }))
  return sseResponse(events)
}
window.matchMedia = () => ({ matches: false, addEventListener(){}, removeEventListener(){} })
window.ResizeObserver = class {
  constructor(callback) { this.callback = callback }
  observe() { this.callback([{ contentRect: { width: 818, height: 640 } }]) }
  disconnect() {}
}
window.EventSource = class { constructor(){} addEventListener(){} close(){} }
window.URL.createObjectURL = blob => { exportedRunBlob = blob; return 'blob:notmyfault-run-export' }
window.URL.revokeObjectURL = () => {}
window.HTMLAnchorElement.prototype.click = function() {
  exportedRunFileName = this.download
  exportedFileNames.push(this.download)
}
// 挂载测试提供页面使用的 bridge 方法和请求结果。
window.pywebview = { api: {
  get_config: async () => {
    configReads++
    if (configReads === 1) throw new Error('bridge not ready')
    const group = eventGroup('mountgrp', 'all'), nested = eventGroup('mountinner', 'all', group.binding_id)
    const events = ['mounttrigger1', 'mounttrigger2', 'mounttrigger3'].map((id, index) => ({ ...trigger(id, index ? {} : { title:'NotmyFault' }, index ? nested.binding_id : group.binding_id), trigger:{ type:'window_title', binding_id:`t_${id}`, params:index ? {} : { title:'NotmyFault' } } }))
    const notify = { binding_id:'a_mount001', type:'notify', params:{ message:'公开内容', secret:'draft-recovery-secret' } }
    const rule = ruleWith([group, ...events, nested, notify], [wire(events[0], group, 'condition', 'event'), wire(events[1], nested, 'condition', 'event'), wire(events[2], nested, 'condition', 'event'), wire(nested, group, 'condition', 'result'), wire(group, notify, 'control', 'result')], { rule_id:'r_mount001', name:'挂载测试规则', folder:'测试' })
    return { rules:[rule] }
  },
  save_config: async (rules, adminKeyPassword = '') => {
    saveConfigCalls.push({ password: adminKeyPassword, rules: JSON.parse(JSON.stringify(rules)) })
    if (requireAdminRulePassword) {
      adminRulePasswordAttempts.push(adminKeyPassword)
      if (!adminKeyPassword) return {
        ok: false,
        code: 'admin_key_required',
        error: '请输入签名私钥密码',
        plugins: ['admin_action'],
      }
      if (adminKeyPassword !== 'dashboard-secret') return {
        ok: false,
        code: 'admin_key_invalid',
        error: '私钥密码错误',
        plugins: ['admin_action'],
      }
      requireAdminRulePassword = false
    }
    savedRulesPayload = JSON.parse(JSON.stringify(rules))
    return { ok: true }
  },
  get_api_token: async () => 'test-token',
  get_engine_status: async () => {
    engineStatusReads++
    if (engineStatusReads === 1) {
      return { api_alive:false, engine_running:false, engine_state:'offline' }
    }
    if (mockEngineState === 'stopping') {
      if (slowStopPolls > 0) slowStopPolls--
      else mockEngineState = 'stopped'
    }
    mockEngineRunning = mockEngineState === 'running'
    return { api_alive:true, engine_running:mockEngineRunning, engine_state:mockEngineState, security_mode:'permissive', last_error:'核心文件完整性校验失败', rules_count:1, triggers_count:1, actions_count:1, pid:1234 }
  },
  stop_engine: async () => {
    mockEngineRunning = false
    if (simulateSlowStop) {
      mockEngineState = 'stopping'
      slowStopPolls = 2
      return { ok:true, stopped:false, stopping:true }
    }
    mockEngineState = 'stopped'
    return { ok:true, stopped:true, stopping:false }
  },
  launch_engine: async () => {
    launchCalls++
    if (mockEngineState !== 'stopped') return { ok:false, error:'engine_stopping' }
    mockEngineState = 'running'
    mockEngineRunning = true
    return { ok:true, api_alive:true, engine_running:true, engine_state:'running' }
  },
  shutdown_engine: async () => ({ ok:true }),
  set_window_state: async (action) => {
    windowStateCalls.push(action)
    return { ok:true, action }
  },
  get_platform_service_status: async () => mockPlatformService,
  install_platform_service: async () => requestPlatformInstallation(),
  get_dashboard_settings: async () => ({ ok:true, resident_on_close:mockResidentOnClose }),
  set_dashboard_settings: async residentOnClose => {
    if (typeof residentOnClose !== 'boolean') {
      return { ok:false, resident_on_close:mockResidentOnClose, error:'驻留设置必须是布尔值' }
    }
    if (mockDashboardSettingsSaveFail) {
      return { ok:false, resident_on_close:mockResidentOnClose, error:'设置文件写入失败' }
    }
    mockResidentOnClose = residentOnClose
    return { ok:true, resident_on_close:mockResidentOnClose }
  },
  request_api: async (path, method, data) => {
    bridgeCalls.push({ path, method, data })
    if (path === '/api/rules' && method === 'GET') return window.pywebview.api.get_config()
    if (path === '/api/rules' && method === 'PUT') return window.pywebview.api.save_config(data.rules, data.admin_key_password)
    if (path === '/api/config/security-status') return failConfigSecurityRead
      ? { ok:false, status:0, error:'后台不可用' } : mockConfigSecurity
    if (path.startsWith('/api/engine/logs')) return { status:0 }
    if (path === '/api/platform') return {
      platform:'windows', session_type:'desktop', capabilities:{
        'audio.control':{ available:true, degraded:false, backend:'pycaw', reason:'' },
        'bluetooth.control':{ available:false, degraded:false, backend:'', reason:'未安装后端' },
      },
    }
    if (path === '/api/settings/ai-drafting' && method === 'GET') {
      if (failAIDraftingRead) return { ok:false, status:0, error:'后台不可用' }
      return { ...mockAiDrafting, api_key_status: mockAiApiKeyStatus }
    }
    if (path === '/api/settings/ai-drafting' && method === 'PUT') {
      mockAiDrafting = {
        enabled: data.enabled === true,
        endpoint_url: typeof data.endpoint_url === 'string' ? data.endpoint_url : '',
        model: typeof data.model === 'string' ? data.model : '',
        api_format: data.api_format === 'responses' ? 'responses' : 'chat_completions',
      }
      return { ok:true, settings:mockAiDrafting }
    }
    if (path === '/api/settings/ai-drafting/api-key' && method === 'PUT') {
      if (typeof data?.api_key !== 'string' || !data.api_key) {
        return { ok:false, error:'API key 不能为空' }
      }
      mockAiApiKeyStatus = 'saved'
      return { ok:true, api_key_status:mockAiApiKeyStatus }
    }
    if (path === '/api/settings/ai-drafting/api-key' && method === 'DELETE') {
      mockAiApiKeyStatus = 'none'
      return { ok:true, api_key_status:mockAiApiKeyStatus }
    }
    if (path === '/api/rules/draft/ai' && method === 'POST') {
      aiDraftCalls.push(data)
      if (mockAiDraftDelay) await new Promise(resolve => setTimeout(resolve, mockAiDraftDelay))
      if (mockAiDraftError) return { ok:false, error:mockAiDraftError }
      return mockAiDraftResult()
    }
    if (path === '/api/rules/approve' && method === 'POST') {
      earlyApprovalAttempts.push(data.admin_key_password || '')
      if (requireEarlyApproval) {
        if (!data.admin_key_password) return { ok:false, code:'admin_key_required', error:'请输入签名私钥密码', plugins:['shutdown_system'] }
        if (data.admin_key_password !== 'dashboard-secret') return { ok:false, code:'admin_key_invalid', error:'私钥密码错误', plugins:['shutdown_system'] }
        requireEarlyApproval = false
      }
      return { ok:true }
    }
    if (path === '/api/rules/validate') {
      const pending = nextRuleValidation
      nextRuleValidation = null
      if (pending) return await pending
      return { ok:true, valid:true, issues:[], summary:{ errors:0, warnings:0 } }
    }
    if (/^\/api\/rules\/\d+\/run$/.test(path) && method === 'POST') {
      if (completeManualRunBeforeResponse) {
        emitTestEvent('workflow_completed', { run_id:'run_test001', status:'succeeded' })
        await pause(60)
      }
      return { ok:true, action_count:1, run_id:'run_test001' }
    }
    if (path === '/api/runs/run_test001/cancel' && method === 'POST') return { ok:true, message:'已请求停止这次运行' }
    if (path.startsWith('/api/runs?')) return { runs:[{
      run_id:'run_mount001', rule_id:'r_mount001', rule_name:'挂载测试规则', event_type:'manual',
      status:'failed', started_at:1723000000, finished_at:1723000000.2,
      duration_ms:200, action_count:1, replayable:false,
      error:{ code:'test_failure', message:'测试动作失败' },
      steps:[{
        step_id:'a_mount001', action_type:'notify', status:'failed', duration_ms:180, attempt:1, error:'测试动作失败',
        input_summary:[{ name:'message', label:'消息', type:'string', display:'文本 · 12 字符', redacted:false }],
        output_summary:[{ name:'delivered', label:'已送达', type:'bool', display:'布尔值', redacted:false }],
      }],
    }, ...additionalRuns].slice(0, Number(new URLSearchParams(path.split('?')[1]).get('limit')) || 100) }
    if (path === '/api/runs/run_test001') return recoveredRun || { run_id:'run_test001', status:'running' }
    if (path === '/api/plugins/toggle') return { ok:true, restart_required:true }
    if (path === '/api/plugins/key-status') return { exists:true, encrypted:true }
    if (path === '/api/plugins/extensions') return {
      commands: [],
      parameter_editors: [
        {
          plugin_id:'hotkey', id:'hotkey_recorder', parameter:'hotkey', value_type:'string',
          command:'capture_hotkey',
          ui:{ control:'button', label:'录制', busy_label:'请按快捷键…', icon:'keyboard' },
        },
        {
          plugin_id:'macro_run', id:'macro_editor', parameter:'macro', data_type:'mouse_macro',
          command:'open_macro', view:'macro_workbench',
          ui:{ control:'button', empty_label:'录制操作宏', icon:'movie', description:'由插件管理' },
        },
      ],
      views: [{ plugin_id:'macro_run', id:'macro_workbench', title:'操作宏编辑器', window_controls:['minimize','restore'] }],
      data_types: [{ plugin_id:'macro_run', id:'mouse_macro', version:1, binding:'private' }],
    }
    if (path === '/api/plugins/macro_run/extensions/views/macro_workbench/page') {
      return { ok:true, html:'<h1>操作宏插件页面</h1>' }
    }
    if (path === '/api/plugins/macro_run/extensions/commands/open_macro/invoke' && method === 'POST') {
      if (data.current_value != null && data.current_value?.$type !== 'com.test.macro/mouse_macro@1') {
        return { ok:false, error:'当前值不是该插件声明的数据' }
      }
      const current = data.current_value?.data || data.current_value || {}
      return { ok:true, session_id:'s_macro', view:'macro_workbench', state:{ steps:current.steps || [] }, close:false }
    }
    if (path === '/api/plugins/macro_run/extensions/commands/start_recording/invoke' && method === 'POST') {
      return { ok:true, session_id:'s_macro', close:false, data:{
        recording:true, event_count:0, elapsed_seconds:0, stop_hotkey:'Ctrl+Shift+F10',
        ...(data.payload?.minimize_window ? { window_action:'minimize' } : {}),
      } }
    }
    if (path === '/api/plugins/macro_run/extensions/commands/commit_macro/invoke' && method === 'POST') {
      const steps = Array.isArray(data.payload?.steps) ? data.payload.steps : []
      return {
        ok:true, session_id:'s_macro', close:true,
        value:{
          '$type':'com.test.macro/mouse_macro@1',
          summary:`1 个操作宏 · ${steps.length} 步`,
          data:{ version:1, steps },
        },
      }
    }
    if (path === '/api/plugins/macro_run/extensions/sessions/s_macro' && method === 'DELETE') {
      if (failNextExtensionClose) {
        failNextExtensionClose = false
        return { ok:false, error:'模拟会话清理失败' }
      }
      return { ok:true }
    }
    if (path === '/api/plugins/hotkey/extensions/commands/capture_hotkey/invoke' && method === 'POST') {
      return { ok:true, session_id:'s_hot', value:'Ctrl+Shift+M', close:true }
    }
    if (path.includes('/api/plugins/list')) {
      if (mockPluginListFail) return { ok:false, status:500, error:'列表读取失败' }
      return pluginListPayload()
    }
    if (path.includes('/api/plugins')) return { triggers: T, actions: A }
    return { ok:true }
  },
} }
window.pywebview.api.list_log_files = async () => [
  { name:'latest.log', mtime:3, lines:1 },
  { name:'A.log', mtime:2, lines:1 },
  { name:'B.log', mtime:1, lines:1 },
]
window.pywebview.api.read_log_entries = async () => []
window.pywebview.api.read_log_file_entries = async name => {
  if (delayHistoricalLogReads) return await new Promise(resolve => pendingHistoricalLogReads.push({ name, resolve }))
  return [{ text:name }]
}
const T = {
  window_title: { id:'window_title', name:'窗口标题检测', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:['native_api','admin'], params:[{ name:'title', label:'窗口标题', type:'string', default:'' }], outputs:[{ name:'matched_title', label:'匹配标题', type:'string', sensitive:true }, { name:'state', label:'窗口状态', type:'string' }] },
  window_title_alt: { id:'window_title_alt', name:'窗口标题备用', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:['native_api'], params:[], outputs:[{ name:'matched_title', label:'匹配标题', type:'string', sensitive:true }] },
  time_schedule: { id:'time_schedule', name:'定时', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:[], params:[], outputs:[] },
  clipboard: { id:'clipboard', name:'剪贴板监控', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:['clipboard','native_api'], params:[], outputs:[] },
}
const A = {
  notify: { id:'notify', name:'显示通知', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:['admin'], params:[{ name:'message', label:'消息', type:'string', default:'' }, { name:'secret', label:'密钥', type:'string', default:'', sensitive:true }], outputs:[{ name:'delivered', label:'已送达', type:'bool' }] },
  shutdown_system: { id:'shutdown_system', name:'关闭电脑', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:['admin'], params:[], outputs:[] },
  macro_run: { id:'macro_run', name:'宏录制动作', description:'d', origin:'builtin', enabled:true, version_code:1, permissions:[], params:[
    { name:'macro', label:'操作宏', type:'plugin_data', data_type:'mouse_macro', value_type:'object', summary:'hidden' },
  ], outputs:[] },
}
// 插件列表的运行时字段用于验证"目录扫描结果"与"会话加载错误"的区分
const pluginListPayload = () => ({
  triggers: T,
  actions: { ...A, ...(mockPluginListExtraActions || {}) },
  ...(mockPluginListRuntime ? { runtime: mockPluginListRuntime } : {}),
})
window.fetch = async (url, options = {}) => {
  const u = String(url); const j = (o) => ({ json: async () => o, ok: true, status: 200 })
  if (u.endsWith('/api/events')) {
    engineConnections++
    engineRequestHeaders = options.headers || {}
    let streamController = null
    return {
      ok: true,
      status: 200,
      body: new ReadableStream({
        start(controller) {
          streamController = controller
          engineEventController = controller
          engineEventControllerClosed = false
          options.signal?.addEventListener('abort', () => controller.error(new DOMException('已停止', 'AbortError')), { once:true })
        },
        cancel() {
          if (engineEventController === streamController) {
            engineEventController = null
            engineEventControllerClosed = true
          }
        },
      }),
    }
  }
  if (u.includes('/api/rules/draft/ai/stream')) {
    aiDraftCalls.push(JSON.parse(options.body || '{}'))
    if (mockAiDraftDelay) await pause(mockAiDraftDelay)
    if (mockAiStreamMode === 'stalled') {
      return await new Promise((_resolve, reject) => {
        options.signal?.addEventListener('abort', () => {
          reject(new DOMException('已停止', 'AbortError'))
        }, { once:true })
      })
    }
    return mockAiStreamResponse()
  }
  if (u.endsWith('/api/plugins/preview')) return j({
    ok:true,
    preview_token:'preview-author-signed',
    plugin:{
      id:'author_signed', name:'作者自签插件', description:'测试副签密码字段',
      version:'1.0', version_code:1, package_name:'com.test.author_signed',
      type:'actions', platform_compatible:true,
    },
    permissions:[], permission_conform:true, permission_errors:[], risks:[],
    schema_valid:true, schema_errors:[], update_diff:{ update:{ kind:'new' } },
  })
  if (u.endsWith('/api/plugins/install')) {
    pluginInstallForms.push(Object.fromEntries(options.body.entries()))
    if (failNextPluginInstall) {
      failNextPluginInstall = false
      return j({ ok:false, error:'版本较低，请强制覆盖后重试' })
    }
    return j({ ok:true, id:'author_signed', restart_required:true })
  }
  if (u.includes('/api/plugins/list')) {
    if (mockPluginListFail) return { ok:false, status:500, json: async () => ({ ok:false, error:'列表读取失败' }) }
    return j(pluginListPayload())
  }
  if (u.includes('/api/plugins')) return j({ triggers: T, actions: A })
  if (u.includes('/api/engine/status')) return j({ running:true, engine_running:true, security_mode:'permissive', rules_count:1, triggers_count:1, actions_count:1, pid:1234 })
  if (u.includes('/api/rules')) return j({ rules: [] })
  return j({})
}

global.window = window
global.document = window.document
global.Event = window.Event
global.CustomEvent = window.CustomEvent
global.FormData = window.FormData
for (const key of Object.getOwnPropertyNames(window)) {
  if (key === 'navigator') continue
  if (!(key in global)) { try { global[key] = window[key] } catch (e) {} }
}
Object.defineProperty(global, 'navigator', { value: window.navigator, configurable: true })
let animationFrameTime = 0
global.requestAnimationFrame = (cb) => setTimeout(() => cb(performance.now() + (animationFrameTime += 16)), 0)
global.cancelAnimationFrame = (id) => clearTimeout(id)
global.fetch = window.fetch  // 覆盖 node 原生 fetch，确保用 mock
const appendToHead = window.document.head.appendChild.bind(window.document.head)
window.document.head.appendChild = element => {
  const result = appendToHead(element)
  if (element.tagName === 'LINK' && element.rel === 'stylesheet') {
    queueMicrotask(() => element.dispatchEvent(new window.Event('load')))
  }
  return result
}

async function checkDraftStreamParser() {
  const originalFetch = window.fetch
  const originalToken = window.pywebview.api.get_api_token
  const bridgeCount = bridgeCalls.length
  const calls = []
  let tokenReads = 0
  const received = []
  const streamText = ': keepalive\r\n\r\nevent: status\r\ndata: {"status":"started"}\r\n\r\nevent: progress\r\ndata: {"phase":"drafting","received":128}\r\n\r\nevent: text\r\ndata: {"delta":"跨块中文"}\r\n\r\nevent: done\r\ndata: {"status":"done"}\r\n\r\n'
  const bytes = textEncoder.encode(streamText)
  const splitAt = textEncoder.encode(': keepalive\r\n\r\nevent: status\r\ndata: {"status":"started"}\r\n\r\nevent: progress\r\ndata: {"phase":"drafting","received":128}\r\n\r\nevent: text\r\ndata: {"delta":"').length + 1
  window.pywebview.api.get_api_token = async () => `stream-token-${++tokenReads}`
  window.fetch = async (_url, options = {}) => {
    calls.push(options)
    if (calls.length === 1) return { ok:false, status:403, json:async () => ({ error:'token stale' }) }
    return sseResponse([
      bytes.slice(0, splitAt),
      bytes.slice(splitAt, splitAt + 7),
      bytes.slice(splitAt + 7),
    ])
  }
  global.fetch = window.fetch
  try {
    await streamRuleDraftWithAI([{ role:'user', content:'测试流' }], {
      signal: new AbortController().signal,
      onEvent: event => received.push(event),
    })
  } finally {
    window.fetch = originalFetch
    window.pywebview.api.get_api_token = originalToken
    global.fetch = originalFetch
  }
  return calls.length === 2
    && tokenReads === 2
    && calls[1]?.headers?.Authorization === 'Bearer stream-token-2'
    && received.map(event => event.type).join('|') === 'status|progress|text|done'
    && received[1]?.data?.phase === 'drafting'
    && received[1]?.data?.received === 128
    && received[2]?.data?.delta === '跨块中文'
    && bridgeCalls.length === bridgeCount
}

const draftStreamParserOk = await checkDraftStreamParser()
console.log((draftStreamParserOk ? 'PASS' : 'FAIL') + ' - AI stream retries preflight auth and parses partial UTF-8 SSE frames')
if (!draftStreamParserOk) process.exitCode = 1

const safeExportProbe = buildRunExport([{
  run_id:'run_export001', rule_name:'导出测试', event_type:'manual', status:'succeeded',
  event_payload:{ secret:'不能导出' },
  steps:[{
    step_id:'a_export001', action_type:'notify', status:'succeeded', params:{ secret:'不能导出' },
    input_summary:[{ name:'message', label:'消息', type:'string', display:'脱敏摘要示例', redacted:false, raw:'不能导出' }],
    evaluated_branches:[{ branch_id:'b_export01', result:false, predicates:[{ node_id:'p_export01', path:'condition', op:'eq', result:false, left:'不能导出', right:'不能导出' }] }, { branch_id:'b_export02', error:{ code:'missing_reference', message:'不能导出' }, predicates:[] }],
  }],
}], { status:'all', timeRange:'7d', actionType:'notify', search:'' }, new Date('2026-08-10T00:00:00Z'))
const safeExportText = JSON.stringify(safeExportProbe)
const safeRunExportOk = safeExportProbe.format === 'NotmyFault run diagnostics'
  && safeExportProbe.filters.time_range === '7d'
  && safeExportProbe.runs[0].duration_ms === null
  && safeExportProbe.runs[0].steps[0].input_summary[0].display === '脱敏摘要示例'
  && safeExportProbe.runs[0].steps[0].evaluated_branches[0].predicates[0].result === false
  && safeExportProbe.runs[0].steps[0].evaluated_branches[1].error.code === 'missing_reference'
  && !Object.hasOwn(safeExportProbe.runs[0].steps[0].evaluated_branches[1], 'result')
  && !safeExportText.includes('不能导出')
  && !safeExportText.includes('event_payload')
  && !safeExportText.includes('params')
console.log((safeRunExportOk?'PASS':'FAIL')+' - run export keeps only redacted diagnostic fields')
if (!safeRunExportOk) process.exitCode = 1

const missingParamsNode = { type:'notify' }
const ensuredParamsOk = ensureParams(missingParamsNode) === missingParamsNode.params
  && Object.keys(missingParamsNode.params).length === 0
const recoveryMain = { binding_id:'a_main001', type:'notify', params:{} }
const recoveryGroup = { binding_id:'a_handler1', type:'action_group', exports:{} }
const recoveryAction = { binding_id:'a_recover1', type:'notify', parent:recoveryGroup.binding_id, params:{ message:'旧值' } }
const beforeRecovery = ruleWith([recoveryMain, recoveryGroup, recoveryAction], [wire(recoveryMain, recoveryGroup, 'failure'), wire(recoveryGroup, recoveryAction, 'entry')])
const afterRecovery = JSON.parse(JSON.stringify(beforeRecovery))
afterRecovery.workflow.nodes.find(node => node.binding_id === 'a_recover1').params.message = '新值'
const recoveryDiff = computeChangeSet(beforeRecovery, afterRecovery, { actions:{ notify:{ params:[{ name:'message', label:'消息' }] } } })
const orderedActions = [
  { binding_id:'a_order001', type:'notify', params:{ first:1, second:2 } },
  { binding_id:'a_order002', type:'notify', params:{} },
]
const orderChanges = computeChangeSet(sequentialRule(orderedActions), sequentialRule([...orderedActions].reverse()), {})
const sameParamsChanges = computeChangeSet(sequentialRule(orderedActions), sequentialRule([{ ...orderedActions[0], params:{ second:2, first:1 } }, orderedActions[1]]), {})
const recoveryDiffOk = recoveryDiff.some(change => change.target === 'graph-node' && change.detail.includes('旧值 → 新值'))
  && summarizeRuleChanges(beforeRecovery, afterRecovery).some(item => item.includes('图块'))
  && orderChanges.some(item => item.target === 'rule' && item.label.includes('连接'))
  && sameParamsChanges.length === 0
console.log((ensuredParamsOk && recoveryDiffOk?'PASS':'FAIL')+' - native graph recovery edits and execution connections remain visible')
if (!ensuredParamsOk || !recoveryDiffOk) process.exitCode = 1

const builtHtml = fs.readFileSync(path.join(distDir, 'index.html'), 'utf8')
const entryPath = builtHtml.match(/<script[^>]*type="module"[^>]*src="([^"]+)"/)?.[1]
if (!entryPath) throw new Error('Dashboard 构建结果缺少入口脚本')
const desktopBridge = window.pywebview
const startupFetch = window.fetch
let prematureApiReads = 0
window.fetch = (...args) => {
  if (String(args[0]).includes('/api/')) prematureApiReads++
  return startupFetch(...args)
}
global.fetch = window.fetch
delete window.pywebview
await import(new URL(entryPath, pathToFileURL(path.resolve(distDir, 'index.html'))).href)
await new Promise(r => setTimeout(r, 100))

const bridgeAbsentHtml = document.getElementById('app').innerHTML
const bridgeAbsentOk = bridgeAbsentHtml === ''
  && prematureApiReads === 0
  && engineStatusReads === 0
  && configReads === 0
console.log((bridgeAbsentOk?'PASS':'FAIL')+' - production entry stays empty and reads no engine or config data before the desktop bridge exists')
if (!bridgeAbsentOk) process.exitCode = 1
window.fetch = startupFetch
global.fetch = startupFetch

window.pywebview = desktopBridge
window.dispatchEvent(new window.Event('pywebviewready'))
await new Promise(r => setTimeout(r, 100))

failConfigSecurityRead = true
const securityReadFailureIsUnavailable = (await getConfigSecurityStatus()).status === 'unavailable'
failConfigSecurityRead = false
failAIDraftingRead = true
let aiSettingsReadFailureThrows = false
try { await getAIDraftingSetting() } catch { aiSettingsReadFailureThrows = true }
failAIDraftingRead = false
console.log((securityReadFailureIsUnavailable && aiSettingsReadFailureThrows?'PASS':'FAIL')+' - settings getters reject unsuccessful bridge responses')
if (!securityReadFailureIsUnavailable || !aiSettingsReadFailureThrows) process.exitCode = 1

const offlineHtml = document.getElementById('app').innerHTML
const offlineStateOk = offlineHtml.includes('引擎未运行')
  && offlineHtml.includes('启动引擎')
  && !document.querySelector('.dashboard-home [aria-busy="true"]')
console.log((offlineStateOk?'PASS':'FAIL')+' - offline home shows the final state without a connection spinner')
if (!offlineStateOk) process.exitCode = 1

window.dispatchEvent(new window.Event('pywebviewready'))
await new Promise(r => setTimeout(r, 100))
const html = document.getElementById('app').innerHTML
const checks = [
  ['engine running', html.includes('运行中')],
]
const startupRetryOk = document.querySelector('.home-engine-metrics')?.textContent.includes('1')
  && !document.querySelector('.dashboard-first-run')
const homeKeepsCapabilitiesOutOfDiagnostics = !document.querySelector('.dashboard-capability-report')
checks.push(['bridge readiness restores engine state without waiting for polling', startupRetryOk])
checks.push(['home diagnostics omit the full platform capability list', homeKeepsCapabilitiesOutOfDiagnostics])
let ok = true
for (const [name, pass] of checks) { console.log((pass?'PASS':'FAIL')+' - '+name); if(!pass) ok=false }
if (!ok) { console.error(html.substring(0, 600)); process.exitCode = 1 }

const homeNav = [...document.querySelectorAll('.nav-item')].find(
  button => button.textContent.includes('首页'),
)
const pauseAutomation = [...document.querySelectorAll('button')].find(
  button => button.textContent.trim() === 'pause暂停',
)
pauseAutomation?.click()
await new Promise(r => setTimeout(r, 50))
const pausedControls = [...document.querySelectorAll('.home-engine-actions .btn')]
const pausedControlsOk = pausedControls.length === 2
  && pausedControls.some(button => button.textContent.includes('启动自动化'))
  && pausedControls.some(button => button.textContent.includes('彻底停止'))
const startupAlertOk = !!document.querySelector('.engine-startup-alert .engine-startup-alert-copy')
  && !!document.querySelector('.engine-startup-alert .btn')
console.log((pausedControlsOk && startupAlertOk?'PASS':'FAIL')+' - paused automation keeps controls and startup failure in separate layouts')
if (!pausedControlsOk || !startupAlertOk) process.exitCode = 1

const rulesNav = [...document.querySelectorAll('.nav-item')].find(
  button => button.textContent.includes('自动化'),
)

// 页面切换会保留自动化页的状态，需要规则库时先退出仍开着的编辑器。
async function openRuleLibrary() {
  rulesNav?.click()
  await pause(50)
  if (document.querySelector('.rule-editor-page')) {
    document.querySelector('.rule-back-btn')?.click()
    const prompt = await waitFor(() => {
      const dialog = document.querySelector('.app-dialog')
      return dialog?.textContent.includes('要放弃这些修改吗？') ? dialog : null
    }, 300)
    ;[...(prompt?.querySelectorAll('button') || [])].find(button => button.textContent.trim() === '放弃')?.click()
  }
  await waitFor('.automation-section-tabs')
  ;[...document.querySelectorAll('.automation-section-tabs button')].find(button => button.textContent.includes('规则'))?.click()
  return waitFor('.automation-rules-section')
}
rulesNav?.click()
await waitFor('.rules-library')
const automationPageOk = document.querySelector('.rules-library')?.textContent.includes('创建、测试和管理这台电脑上的自动化')
  && !document.querySelector('.automation-create-panel')
;[...document.querySelectorAll('.rules-library button')].find(button => button.textContent.includes('创建自动化'))?.click()
await new Promise(r => setTimeout(r, 40))
const disabledAiCreateOk = document.querySelector('.rule-title-capsule')?.textContent.includes('新规则')
  && !document.querySelector('.automation-create-panel')
  && !document.querySelector('#natural-draft-description')
  && !document.querySelector('.automation-template')
document.querySelector('.rule-title-edit')?.click()
await pause(20)
const invalidName = document.querySelector('.rule-title-capsule input')
invalidName.value = ''; invalidName.dispatchEvent(new window.Event('input', { bubbles:true }))
await pause(30)
const compactValidation = document.querySelector('.flow-validation')
const compactValidationOk = compactValidation
  && !compactValidation.classList.contains('expanded')
  && !compactValidation.querySelector('.flow-validation-list')
  && !!compactValidation.querySelector('.flow-validation-preview')
compactValidation?.querySelector('.flow-validation-toggle')?.click()
await new Promise(r => setTimeout(r, 20))
const validationExpandsOnDemand = document.querySelector('.flow-validation.expanded .flow-validation-list')
console.log((automationPageOk && disabledAiCreateOk?'PASS':'FAIL')+' - AI-off creation opens a blank editor without draft surfaces')
console.log((compactValidationOk && validationExpandsOnDemand?'PASS':'FAIL')+' - rule validation stays compact until expanded')
if (!automationPageOk || !disabledAiCreateOk || !compactValidationOk || !validationExpandsOnDemand) process.exitCode = 1
invalidName.value = '新规则'; invalidName.dispatchEvent(new window.Event('input', { bubbles:true }))
await pause(30)
document.querySelector('.rule-back-btn')?.click()
const earlyLeavePrompt = await waitFor(() => {
  const dialog = document.querySelector('.app-dialog')
  return dialog?.textContent.includes('要放弃这些修改吗？') ? dialog : null
}, 300)
;[...(earlyLeavePrompt?.querySelectorAll('button') || [])].find(button => button.textContent.trim() === '放弃')?.click()
await waitFor('.rules-library')
await new Promise(r => setTimeout(r, 50))
const earlySettingsNav = [...document.querySelectorAll('.nav-item')].find(
  button => button.textContent.includes('设置'),
)
earlySettingsNav?.click()
await waitFor('.settings-root-list')
;[...document.querySelectorAll('.settings-root-list button')].find(button => button.textContent.includes('AI 功能'))?.click()
await new Promise(r => setTimeout(r, 20))
const earlyAiEnabled = document.querySelector('.ai-drafting-settings input[type="checkbox"]')
earlyAiEnabled?.click()
await new Promise(r => setTimeout(r, 50))
rulesNav?.click()
await new Promise(r => setTimeout(r, 50))
;[...document.querySelectorAll('.rules-library button')].find(button => button.textContent.includes('创建自动化'))?.click()
await new Promise(r => setTimeout(r, 40))
const automationTemplatesOk = [...document.querySelectorAll('.automation-template')].some(
  button => button.textContent.includes('U盘插入后备份文件'),
) && [...document.querySelectorAll('.automation-template')].some(
  button => button.textContent.includes('每天固定时间提醒我') && button.textContent.includes('可以直接使用'),
) && !document.querySelector('.natural-draft-panel')
  && !document.querySelector('#natural-draft-description')
  && !templateAvailability({ triggerType:'blocked', actionTypes:[] }, {
    schema:{ triggers:{ blocked:{ availability:'unavailable', unavailable_reasons:['缺少设备'] } } },
  }).available
console.log((automationTemplatesOk?'PASS':'FAIL')+' - AI-on creation keeps templates without the legacy draft card')
if (!automationTemplatesOk) process.exitCode = 1

const openQuickCreate = () => [...document.querySelectorAll('.automation-create-panel button')].find(
  button => button.textContent.includes('自己搭一个'),
)
const openBlankRule = () => [...document.querySelectorAll('.automation-create-panel button')].find(
  button => button.textContent.includes('空白规则'),
)
openQuickCreate()?.click()
await new Promise(r => setTimeout(r, 100))
;[...document.querySelectorAll('.quick-create-option')].find(button => button.textContent.includes('定时'))?.click()
await new Promise(r => setTimeout(r, 30))
const quickCreateSecondStepOk = document.querySelector('.quick-create-dialog')?.textContent.includes('接着要做什么')
  && document.querySelector('.quick-create-sentence')?.textContent.includes('定时')
;[...document.querySelectorAll('.quick-create-option')].find(button => button.textContent.includes('显示通知'))?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.quick-create-foot button')].find(button => button.textContent.includes('在编辑器中继续'))?.click()
await new Promise(r => setTimeout(r, 80))
const quickCreateDraftOk = document.querySelector('.rule-title-capsule')?.textContent.includes('定时后显示通知')
  && document.querySelector('.graph-node-trigger .graph-node-head-title')?.textContent === '触发器'
  && document.querySelector('.graph-node-action')?.textContent.includes('显示通知')
console.log((quickCreateSecondStepOk && quickCreateDraftOk?'PASS':'FAIL')+' - automation page opens a real prefilled rule draft')
if (!quickCreateSecondStepOk || !quickCreateDraftOk) process.exitCode = 1
document.querySelector('.rule-back-btn')?.click()
const quickCreateLeavePrompt = await waitFor(() => {
  const dialog = document.querySelector('.app-dialog')
  return dialog?.textContent.includes('要放弃这些修改吗？') ? dialog : null
})
if (!quickCreateLeavePrompt) throw new Error('Quick Create 返回后未显示离开确认框')
const discardQuickCreate = [...quickCreateLeavePrompt.querySelectorAll('button')].find(
  button => button.textContent.trim() === '放弃',
)
if (!discardQuickCreate) throw new Error('Quick Create 离开确认框缺少“放弃”按钮')
discardQuickCreate.click()
const ruleLibraryAfterQuickCreate = await waitFor(() => (
  !document.querySelector('.rule-editor-page') && document.querySelector('.rule-library-row')
))
if (!ruleLibraryAfterQuickCreate || document.querySelector('.app-dialog')) {
  throw new Error('确认放弃 Quick Create 草稿后未返回规则库')
}
ruleLibraryAfterQuickCreate.click()
if (!await waitFor('.rule-title-capsule')) throw new Error('点击规则库行后未打开规则编辑器')
document.querySelector('.rule-title-edit')?.click()
await new Promise(r => setTimeout(r, 20))
const ruleNameInput = document.querySelector('.rule-title-capsule input')
ruleNameInput.value = '临时规则名称'
ruleNameInput.dispatchEvent(new window.Event('input', { bubbles: true }))
await new Promise(r => setTimeout(r, 350))
const draftRecovery = JSON.parse(window.localStorage.getItem('notmyfault.ruleDraft.v1') || 'null')
const draftRecoveryStored = /^r_[a-z0-9_]{6,64}$/.test(draftRecovery?.ruleId || '')
  && !Object.prototype.hasOwnProperty.call(draftRecovery || {}, 'ruleIndex')
  && !JSON.stringify(draftRecovery).includes('draft-recovery-secret')
  && !Object.prototype.hasOwnProperty.call(ruleActions(draftRecovery?.draft).find(action => action.binding_id === 'a_mount001')?.params || {}, 'secret')
const undoDraftButton = document.querySelector('.rule-history-actions button:first-child')
undoDraftButton?.click()
await new Promise(r => setTimeout(r, 80))
const undoDraftOk = document.querySelector('.rule-title-capsule input')?.value === '挂载测试规则'
const draftRecoveryCleared = !window.localStorage.getItem('notmyfault.ruleDraft.v1')
console.log((undoDraftOk?'PASS':'FAIL')+' - rule draft supports undo history')
if (!undoDraftOk) process.exitCode = 1
console.log((draftRecoveryStored && draftRecoveryCleared?'PASS':'FAIL')+' - unsaved draft recovery follows the history state')
if (!draftRecoveryStored || !draftRecoveryCleared) process.exitCode = 1
window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
await new Promise(r => setTimeout(r, 20))

document.querySelector('.graph-node-event_group .group-toggle')?.click()
await pause(250)
document.querySelector('.graph-node-trigger .graph-node-data-summary button:last-child')?.click()
await new Promise(r => setTimeout(r, 20))
const outputPort = document.querySelector('.graph-node-trigger .data-port-column-output .data-port-dot')
outputPort?.dispatchEvent(new window.MouseEvent('pointerdown', {
  bubbles: true, button: 0, clientX: 80, clientY: 160,
}))
await new Promise(r => setTimeout(r, 20))
document.querySelector('.graph-node-action .data-port-column-input .data-port-row')?.dispatchEvent(
  new window.MouseEvent('pointerup', { bubbles: true, button: 0, clientX: 330, clientY: 160 }),
)
await new Promise(r => setTimeout(r, 20))

await pause(400)
const groupedRule = bridgeCalls.filter(call => call.path === '/api/rules/validate').at(-1)?.data.rule
const firstTrigger = getGraphTriggers(groupedRule || {})[0]
let graphModesOk = !!firstTrigger
for (const mode of ['canvas']) {
  await pause(30)
  const checksBefore = bridgeCalls.filter(call => call.path === '/api/rules/validate').length
  let replyToCheck
  nextRuleValidation = new Promise(resolve => { replyToCheck = resolve })
  document.querySelector('.rule-check-btn')?.click()
  const closeCheck = await waitFor('.flow-validation-close')
  closeCheck?.click()
  await pause(20)
  const closedWhilePending = !!document.querySelector('.rule-check-btn:disabled') && !document.querySelector('.flow-validation')
  replyToCheck({ ok:true, valid:true, issues:[{ severity:'warning', message:'检查返回的提醒' }] })
  await waitFor('.rule-check-btn:not(:disabled)')
  graphModesOk &&= closedWhilePending && !document.querySelector('.flow-validation')
    && document.querySelector('.rule-check-count.warning')?.textContent === '1'
  const checksAfter = bridgeCalls.filter(call => call.path === '/api/rules/validate')
  const checked = checksAfter.at(-1)?.data.rule
  graphModesOk &&= checksAfter.length === checksBefore + 1
    && checked?.workflow?.entry === null && !Object.hasOwn(checked, 'actions')
    && getGraphTriggers(checked)[0]?.binding_id === firstTrigger.binding_id
    && ruleActions(checked).find(action => action.binding_id === 'a_mount001')?.params?.message?.$ref?.node === firstTrigger.binding_id
    && document.querySelectorAll('.rule-editor-page main').length === 1
    && !document.querySelector('.editor-mode-switch')
}
console.log((graphModesOk?'PASS':'FAIL')+' - canvas preserves graph trigger identities and references, and manual checks validate immediately')
if (!graphModesOk) process.exitCode = 1
await pause(30)

const protectedTrigger = document.querySelector('[data-node-id="action-a_mounttrigger1"]')
protectedTrigger?.querySelector('button[aria-label="删除节点"]')?.click()
await pause(30)
const referenceProtected = document.querySelector('.app-dialog')?.textContent.includes('节点仍被引用')
  && !!document.querySelector('[data-node-id="action-a_mounttrigger1"]')
console.log((referenceProtected?'PASS':'FAIL')+' - deleting a referenced trigger requires changing its data consumers first')
if (!referenceProtected) process.exitCode = 1
document.querySelector('.app-dialog .btn-filled')?.click()
await pause(30)

const saveRun = [...document.querySelectorAll('button')].find(
  button => button.textContent.includes('测试规则'),
)
requireAdminRulePassword = true
saveRun?.click()
await new Promise(r => setTimeout(r, 30))
let adminPasswordInput = document.querySelector('.app-dialog-password')
if (adminPasswordInput) {
  adminPasswordInput.value = 'wrong-secret'
  adminPasswordInput.dispatchEvent(new window.Event('input', { bubbles: true }))
  await new Promise(r => setTimeout(r, 10))
  document.querySelector('.app-dialog .btn-filled')?.click()
}
await new Promise(r => setTimeout(r, 30))
const rejectedPasswordVisible = document.querySelector('.app-dialog .test-field-error')
  ?.textContent.includes('私钥密码错误')
adminPasswordInput = document.querySelector('.app-dialog-password')
if (adminPasswordInput) {
  adminPasswordInput.value = 'dashboard-secret'
  adminPasswordInput.dispatchEvent(new window.Event('input', { bubbles: true }))
  await new Promise(r => setTimeout(r, 10))
  document.querySelector('.app-dialog .btn-filled')?.click()
}
await new Promise(r => setTimeout(r, 100))
const adminPasswordGateOk = rejectedPasswordVisible
  && adminRulePasswordAttempts.join('|') === '|wrong-secret|dashboard-secret'
console.log((adminPasswordGateOk?'PASS':'FAIL')+' - strict admin rule save asks Dashboard for the private-key password')
if (!adminPasswordGateOk) {
  console.error(JSON.stringify({ rejectedPasswordVisible, adminRulePasswordAttempts }))
  console.error(document.querySelector('.app-dialog')?.textContent)
  process.exitCode = 1
}
const testPrepDialog = document.querySelector('.test-prep-dialog')
const testPrepShowsRoute = testPrepDialog?.textContent.includes('模拟触发数据')
  && testPrepDialog?.textContent.includes('运行当前规则')
  && testPrepDialog?.textContent.includes('查看每步结果')
  && testPrepDialog?.textContent.includes('选择执行范围')
  && testPrepDialog?.textContent.includes('结果检查')
const sensitiveTestInput = testPrepDialog?.querySelector('input[type="password"]')
const reusableTestInput = testPrepDialog?.querySelector('input[type="text"]')
if (sensitiveTestInput) {
  sensitiveTestInput.value = '测试敏感标题'
  sensitiveTestInput.dispatchEvent(new window.Event('input', { bubbles: true }))
}
if (reusableTestInput) {
  reusableTestInput.value = 'opened'
  reusableTestInput.dispatchEvent(new window.Event('input', { bubbles: true }))
}
const rangeModeSelect = testPrepDialog?.querySelector('.test-range-controls select')
if (rangeModeSelect) {
  rangeModeSelect.value = 'from'
  rangeModeSelect.dispatchEvent(new window.Event('change', { bubbles: true }))
}
await new Promise(r => setTimeout(r, 20))
const rangeStartSelect = testPrepDialog?.querySelectorAll('.test-range-controls select')[1]
if (rangeStartSelect) { rangeStartSelect.value = 'a_mount001'; rangeStartSelect.dispatchEvent(new window.Event('change', { bubbles:true })) }
await pause(20)
;[...(testPrepDialog?.querySelectorAll('button') || [])].find(
  button => button.textContent.includes('添加检查项'),
)?.click()
await new Promise(r => setTimeout(r, 20))
const assertionExpected = testPrepDialog?.querySelector('.test-assertion-row input')
if (assertionExpected) {
  assertionExpected.value = 'true'
  assertionExpected.dispatchEvent(new window.Event('input', { bubbles: true }))
}
;[...(testPrepDialog?.querySelectorAll('button') || [])].find(
  button => button.textContent.includes('用这些数据运行'),
)?.click()
await new Promise(r => setTimeout(r, 100))
const savedTestData = window.localStorage.getItem('notmyfault.ruleTestData.v1') || ''
const testPrepSafe = testPrepShowsRoute && !!sensitiveTestInput
  && !savedTestData.includes('测试敏感标题')
  && savedTestData.includes('opened')
console.log((testPrepSafe?'PASS':'FAIL')+' - test preparation groups data and never persists sensitive values')
if (!testPrepSafe) process.exitCode = 1
const stopTestButton = [...document.querySelectorAll('.test-result-dialog button')].find(
  button => button.textContent.includes('停止测试'),
)
stopTestButton?.click()
await new Promise(r => setTimeout(r, 30))
const testRunCanStop = !!stopTestButton && bridgeCalls.some(call =>
  call.path === '/api/runs/run_test001/cancel' && call.method === 'POST'
)
console.log((testRunCanStop?'PASS':'FAIL')+' - a running manual test can be stopped')
if (!testRunCanStop) process.exitCode = 1
const manualTestStayedLocked = [...document.querySelectorAll('button')].find(
  button => button.textContent.includes('测试中'),
)?.disabled === true
recoveredRun = { run_id:'run_test001', status:'cancelled' }
const recoveredTestController = engineEventController
engineEventController = null
engineEventControllerClosed = true
recoveredTestController?.close()
await waitFor(() => [...document.querySelectorAll('button')].find(
  button => button.textContent.includes('测试规则') && !button.disabled,
), 2000)
const manualTestUnlockedAtTerminal = [...document.querySelectorAll('button')].find(
  button => button.textContent.includes('测试规则'),
)?.disabled === false
console.log((manualTestStayedLocked && manualTestUnlockedAtTerminal?'PASS':'FAIL')+' - manual test recovers its terminal status after an SSE disconnect')
if (!manualTestStayedLocked || !manualTestUnlockedAtTerminal) {
  console.error(JSON.stringify({ manualTestStayedLocked, manualTestUnlockedAtTerminal, engineConnections, runReads:bridgeCalls.filter(call => call.path === '/api/runs/run_test001') }))
  process.exitCode = 1
}
;[...document.querySelectorAll('.test-result-dialog button')].find(
  button => button.textContent.includes('关闭'),
)?.click()
await new Promise(r => setTimeout(r, 20))
saveRun?.click()
await new Promise(r => setTimeout(r, 100))
const restoredTestDialog = document.querySelector('.test-prep-dialog')
const testDataRestored = restoredTestDialog?.querySelector('input[type="text"]')?.value === 'opened'
  && restoredTestDialog?.querySelector('input[type="password"]')?.value === ''
console.log((testDataRestored?'PASS':'FAIL')+' - test preparation restores only non-sensitive values')
if (!testDataRestored) process.exitCode = 1
;[...restoredTestDialog.querySelectorAll('button')].find(
  button => button.textContent.includes('取消'),
)?.click()
await new Promise(r => setTimeout(r, 20))
const snapshotCall = bridgeCalls.find(call => call.path === '/api/rules/0/run')
const snapshotBinding = ruleActions(snapshotCall?.data?.rule).find(action => action.binding_id === 'a_mount001')?.params?.message?.$ref
const snapshotOk = snapshotCall?.data?.rule?.name === '挂载测试规则'
  && /^r_[a-z0-9_]{6,64}$/.test(snapshotCall?.data?.rule?.rule_id || '')
  && snapshotBinding?.scope === 'trigger'
  && snapshotBinding?.path?.[0] === 'matched_title'
  && Object.values(snapshotCall?.data?.trigger_payloads || {}).some(payload => payload.matched_title === '测试敏感标题')
  && snapshotCall?.data?.start_step_id === 'a_mount001'
  && snapshotCall?.data?.test_assertions?.[0]?.step_id === 'a_mount001'
  && snapshotCall?.data?.test_assertions?.[0]?.expected === true
console.log((snapshotOk?'PASS':'FAIL')+' - test-rule sends exact saved rule snapshot')
if (!snapshotOk) process.exitCode = 1

const emitTestEvent = (name, data) => engineEventController.enqueue(
  textEncoder.encode(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`),
)
// 20 秒提示由 setTimeout 触发，测试先接住它再手动调用。
async function startObservedTest() {
  recoveredRun = null
  saveRun.click()
  await waitFor(() => document.querySelector('.test-prep-dialog'), 2000)
  const originalSetTimeout = globalThis.setTimeout
  let showLongRunningHint
  globalThis.setTimeout = (callback, delay, ...args) => {
    if (delay === 20000) showLongRunningHint = () => callback(...args)
    return originalSetTimeout(callback, delay, ...args)
  }
  try {
    ;[...document.querySelectorAll('.test-prep-dialog button')].find(
      button => button.textContent.includes('用这些数据运行'),
    ).click()
    await waitFor(() => showLongRunningHint, 2000)
  } finally {
    globalThis.setTimeout = originalSetTimeout
  }
  return showLongRunningHint
}
async function closeTestDialog() {
  ;[...document.querySelectorAll('.test-result-dialog button')].find(button => button.textContent.includes('关闭')).click()
  await pause(30)
}
const observedEventData = { run_id:'run_test001', step_id:'a_mount001', action_type:'notify' }

recoveredRun = null
const readyEventController = await waitFor(
  () => !engineEventControllerClosed && engineEventController,
  3000,
)
if (!readyEventController) throw new Error('early terminal 测试开始前 SSE 连接未恢复')
completeManualRunBeforeResponse = true
saveRun.click()
await waitFor(() => document.querySelector('.test-prep-dialog'), 2000)
if (!document.querySelector('.test-prep-dialog')) throw new Error('终态先于响应测试未打开测试准备窗口：' + document.querySelector('.app-dialog')?.textContent)
;[...document.querySelectorAll('.test-prep-dialog button')].find(
  button => button.textContent.includes('用这些数据运行'),
).click()
await waitFor(() => document.querySelector('.test-result-dialog .test-summary'), 2000)
if (!document.querySelector('.test-result-dialog .test-summary')) throw new Error('终态先于响应测试未显示结果摘要：' + document.querySelector('.app-dialog')?.textContent)
completeManualRunBeforeResponse = false
const earlyTerminalUnlocksManualTest = [...document.querySelectorAll('button')].some(
  button => button.textContent.includes('测试规则') && !button.disabled,
)
console.log((earlyTerminalUnlocksManualTest?'PASS':'FAIL')+' - a terminal event before the run response clears the manual test lock')
if (!earlyTerminalUnlocksManualTest) process.exitCode = 1
await closeTestDialog()

for (const [eventName, runStatus, stepStatus] of [
  ['action_executed', 'succeeded', 'ok'],
  ['action_cancelled', 'cancelled', 'cancelled'],
  ['action_timed_out', 'timed_out', 'timed_out'],
]) {
  const showLongRunningHint = await startObservedTest()
  const eventData = { ...observedEventData }
  emitTestEvent('run.step.waiting', eventData)
  await waitFor(() => document.querySelector('.test-step-waiting'), 2000)
  showLongRunningHint()
  await pause(20)
  const runningHint = document.querySelector('.test-summary')?.textContent
  emitTestEvent(eventName, { ...eventData, error:{ message:'运行已结束' } })
  emitTestEvent('workflow_completed', { run_id:'run_test001', status:runStatus })
  await waitFor(() => document.querySelector(`.test-step-${stepStatus}`), 2000)
  await pause(20)
  const terminalDialog = document.querySelector('.test-result-dialog')
  const terminalReplacesWaiting = terminalDialog.querySelectorAll('.test-step').length === 1
    && !terminalDialog.querySelector('.test-step-waiting, .test-step-running')
    && runningHint && terminalDialog.querySelector('.test-summary')?.textContent !== runningHint
    && ![...terminalDialog.querySelectorAll('button')].some(button => button.textContent.includes('停止测试'))
  console.log((terminalReplacesWaiting?'PASS':'FAIL') + ` - ${runStatus} replaces the pending step and long-running hint`)
  if (!terminalReplacesWaiting) process.exitCode = 1
  await closeTestDialog()
}

// 排队中的测试运行被丢弃时立即结束等待并显示原因。
{
  await startObservedTest()
  emitTestEvent('run.step.waiting', { ...observedEventData })
  await waitFor(() => document.querySelector('.test-step-waiting'), 2000)
  emitTestEvent('run_dropped', {
    run_id:'run_other', rule_id:'r_mount001', status:'dropped', reason:'其他运行的丢弃原因',
  })
  await pause(50)
  const otherRunIgnored = !!document.querySelector('.test-step-waiting')
    && !document.querySelector('.test-result-dialog .test-summary')?.textContent
    && [...document.querySelectorAll('.test-result-dialog button')].some(button => button.textContent.includes('停止测试'))
  console.log((otherRunIgnored?'PASS':'FAIL')+' - run_dropped for another run leaves the test dialog untouched')
  if (!otherRunIgnored) process.exitCode = 1

  emitTestEvent('run_dropped', {
    run_id:'run_test001', rule_id:'r_mount001', status:'dropped', reason:'规则已被修改',
  })
  await waitFor(() => document.querySelector('.test-result-dialog .test-summary')?.textContent.includes('运行已丢弃'), 2000)
  const droppedDialog = document.querySelector('.test-result-dialog')
  const droppedEndsTest = droppedDialog.textContent.includes('运行已丢弃：规则已被修改')
    && droppedDialog.querySelector('.test-summary')?.classList.contains('test-summary-err')
    && !droppedDialog.querySelector('.test-step-waiting, .test-step-running')
    && ![...droppedDialog.querySelectorAll('button')].some(button => button.textContent.includes('停止测试'))
  console.log((droppedEndsTest?'PASS':'FAIL')+' - run_dropped ends the test dialog with the drop reason before the long-running hint')
  if (!droppedEndsTest) process.exitCode = 1
  await closeTestDialog()
}

for (const replyFails of [false, true]) {
  await startObservedTest()
  emitTestEvent('run.step.waiting', { ...observedEventData })
  await waitFor(() => document.querySelector('.test-step-waiting'), 2000)
  const requestApi = window.pywebview.api.request_api
  let finishCancel
  window.pywebview.api.request_api = (...args) => {
    if (args[0] !== '/api/runs/run_test001/cancel') return requestApi(...args)
    return new Promise((resolve, reject) => {
      finishCancel = () => replyFails ? reject(new Error('连接已关闭')) : resolve({ ok:true })
    })
  }
  try {
    ;[...document.querySelectorAll('.test-result-dialog button')].find(button => button.textContent.includes('停止测试')).click()
    await waitFor(() => finishCancel, 2000)
    emitTestEvent('action_cancelled', { ...observedEventData, error:{ message:'运行已取消' } })
    emitTestEvent('workflow_completed', { run_id:'run_test001', status:'cancelled' })
    await waitFor(() => document.querySelector('.test-step-cancelled')
      && ![...document.querySelectorAll('.test-result-dialog button')].some(button => button.textContent.includes('正在停止')), 2000)
    const completedSummary = document.querySelector('.test-result-dialog .test-summary').textContent
    finishCancel()
    await pause(30)
    const completedDialog = document.querySelector('.test-result-dialog')
    const replyCannotChangeCompletion = completedDialog.querySelector('.test-summary').textContent === completedSummary
      && !completedDialog.querySelector('.test-step-waiting, .test-step-running')
      && document.querySelectorAll('.nmf-dialog-backdrop').length === 1
    console.log((replyCannotChangeCompletion?'PASS':'FAIL') + ` - late cancellation ${replyFails?'failure':'reply'} preserves completed UI`)
    if (!replyCannotChangeCompletion) process.exitCode = 1
  } finally {
    window.pywebview.api.request_api = requestApi
    await closeTestDialog()
  }
}

// 同一个步骤先等待再失败时只留一条失败记录，测试等流程结束后才收尾。
{
  const showLongRunningHint = await startObservedTest()
  emitTestEvent('run.step.waiting', { ...observedEventData })
  await waitFor(() => document.querySelector('.test-step-waiting'), 2000)
  showLongRunningHint()
  await pause(20)
  emitTestEvent('error', { ...observedEventData, error:{ code:'action_execution_failed', message:'写文件失败' },
    input_summary:[{ name:'message', label:'消息', display:'公开内容' }] })
  await waitFor(() => document.querySelector('.test-step-fail'), 2000)
  await pause(20)
  const failedDialog = document.querySelector('.test-result-dialog')
  const failureKeepsObservation = failedDialog.querySelectorAll('.test-step').length === 1
    && failedDialog.querySelectorAll('.test-step-fail').length === 1
    && !failedDialog.querySelector('.test-step-waiting, .test-step-running')
    && failedDialog.textContent.includes('写文件失败')
    && failedDialog.textContent.includes('公开内容')
    && [...failedDialog.querySelectorAll('button')].some(button => button.textContent.includes('停止测试'))
  console.log((failureKeepsObservation?'PASS':'FAIL') + ' - step failure replaces the waiting step and keeps the test observable')
  if (!failureKeepsObservation) process.exitCode = 1
  emitTestEvent('workflow_completed', { run_id:'run_test001', status:'succeeded' })
  await waitFor(() => document.querySelector('.test-result-dialog .test-summary')?.textContent.includes('流程已完成'), 2000)
  const continuedAfterFailure = document.querySelectorAll('.test-result-dialog .test-step-fail').length === 1
    && ![...document.querySelectorAll('.test-result-dialog button')].some(button => button.textContent.includes('停止测试'))
  console.log((continuedAfterFailure?'PASS':'FAIL') + ' - handled failure lets the run finish without a duplicate step card')
  if (!continuedAfterFailure) process.exitCode = 1
  await closeTestDialog()
}

// 补救完成并继续执行时，步骤保留失败原因和补救结果。
{
  const showLongRunningHint = await startObservedTest()
  showLongRunningHint()
  emitTestEvent('error', { ...observedEventData, error:{ code:'action_execution_failed', message:'通知失败' } })
  await waitFor(() => document.querySelector('.test-step-fail'), 2000)
  emitTestEvent('run.recovery.entered', { ...observedEventData, recovery_group_id:'a_recoverygroup' })
  emitTestEvent('run.recovery.completed', { ...observedEventData, recovery_group_id:'a_recoverygroup' })
  await pause(20)
  const recoveryDialog = document.querySelector('.test-result-dialog')
  const recoveryKeepsObservation = recoveryDialog.querySelector('.test-step-fail')?.textContent.includes('补救完成')
    && recoveryDialog.querySelector('.test-step-fail')?.textContent.includes('a_recoverygroup')
    && [...recoveryDialog.querySelectorAll('button')].some(button => button.textContent.includes('停止测试'))
  console.log((recoveryKeepsObservation?'PASS':'FAIL') + ' - recovery keeps the failed step and the test observable')
  if (!recoveryKeepsObservation) process.exitCode = 1
  emitTestEvent('workflow_completed', { run_id:'run_test001', status:'recovered' })
  await waitFor(() => document.querySelector('.test-result-dialog .test-summary')?.textContent.includes('测试已补救'), 2000)
  const recoveredOutcome = document.querySelector('.test-result-dialog .test-summary')?.textContent.includes('测试已补救')
    && document.querySelector('.test-result-dialog .test-step-fail')?.textContent.includes('补救完成')
  console.log((recoveredOutcome?'PASS':'FAIL') + ' - recovered run reports the outcome after recovery')
  if (!recoveredOutcome) process.exitCode = 1
  await closeTestDialog()
}

// 事件组先失败、补救路径又缺绑定值时，失败记录只更新一条并结束测试观察。
{
  const showLongRunningHint = await startObservedTest()
  showLongRunningHint()
  emitTestEvent('error', { ...observedEventData, action_type:'event_group',
    error:{ code:'condition_evaluation_failed', message:'条件判断失败' },
    evaluated_branches:[{ branch_id:'b_first001', result:false, predicates:[{ node_id:'a_compare01', op:'eq', result:false }] }] })
  await waitFor(() => document.querySelector('.test-step-fail'), 2000)
  emitTestEvent('workflow_failed', { ...observedEventData, action_type:'event_group', branch:'b_first001',
    error:{ code:'missing_binding_value', message:'缺少绑定值' } })
  await waitFor(() => document.querySelector('.test-result-dialog .test-summary')?.textContent.includes('有步骤执行失败'), 2000)
  const failedStep = document.querySelector('.test-result-dialog .test-step-fail')
  const bindingFailureEndsWatch = document.querySelectorAll('.test-result-dialog .test-step-fail').length === 1
    && ![...document.querySelectorAll('.test-result-dialog button')].some(button => button.textContent.includes('停止测试'))
    && failedStep?.textContent.includes('缺少绑定值')
    && failedStep?.textContent.includes('b_first001')
    && !!failedStep?.querySelector('.test-condition-results')
  console.log((bindingFailureEndsWatch?'PASS':'FAIL') + ' - binding failure updates the failed step and ends the test watch')
  if (!bindingFailureEndsWatch) process.exitCode = 1
  await closeTestDialog()
}

// D. requestTestContext：空 path（完整 payload）必须写入 trigger_payloads / event_payload
const { buildAllTestInputFields, buildPreparedTestContext, buildTestInputFields, requestTestContext } = await import('../src/lib/bindings.js')
const ctxSchema = {
  triggers: { window_title: { name:'窗口标题检测', outputs:[{ name:'matched_title', label:'匹配标题', type:'string' }] } },
  actions: {},
}
const ctxTrigger = { type:'trigger', binding_id:'a_full01', trigger:{ binding_id:'t_full01', type:'window_title', params:{} }, occurrence:'occurred' }
const ctxActions = [
  { binding_id:'a_1', type:'notify', params:{ message:{ $ref:{ scope:'trigger', node:'t_full01', path:[] } } } },
  { binding_id:'a_2', type:'notify', params:{ message:{ $ref:{ scope:'event', path:[] } } } },
]
const ctxRule = ruleWith([ctxTrigger, ...ctxActions], [wire(ctxTrigger, ctxActions[0], 'control', 'event'), wire(ctxActions[0], ctxActions[1])])
const promptInputs = ['{"matched_title":"记事本 - 无标题","count":9007199254740993}', '{"type":"window_title","payload":{}}']
const testCtx = requestTestContext(ctxRule, ctxSchema, () => promptInputs.shift())
const fullPayloadOk = testCtx?.trigger_payloads?.t_full01?.matched_title === '记事本 - 无标题'
  && testCtx?.event_payload?.type === 'window_title'
  && testCtx?.trigger_payloads?.t_full01?.count?.$nmf_value?.data === '9007199254740993'
  && ['{"limit":1e400}', '{"limit":000009007199254740993}'].every(text => {
    try { requestTestContext(ctxRule, ctxSchema, () => text); return false } catch { return true }
  })
console.log((fullPayloadOk?'PASS':'FAIL')+' - requestTestContext writes full payload for empty path')
if (!fullPayloadOk) process.exitCode = 1

const preparedContext = buildPreparedTestContext([
  { key:'count', scope:'event', node:'', path:['count'], type:'number', required:true },
  { key:'ready', scope:'event', node:'', path:['ready'], type:'bool', required:true },
  { key:'meta', scope:'trigger', node:'t_full01', path:['meta'], type:'object', required:true },
  { key:'precise', scope:'variable', node:'v_precise01', path:[], valueType:'int', required:true },
  { key:'nested', scope:'step', node:'a_nested01', path:['rows', 0, '名称'], valueType:'text', required:true },
], { count:'12.5', ready:true, meta:'{"source":"test","count":9007199254740993}', precise:'9007199254740993', nested:'条目' })
let unsafeContextRejected = false
try {
  buildPreparedTestContext([{ key:'unsafe', scope:'event', path:['__proto__', 'polluted'], type:'string' }], { unsafe:'yes' })
} catch { unsafeContextRejected = true }
const encodedInputCases = [
  ['int', 'int', '9007199254740993'],
  ['decimal', 'decimal', '9007199254740993.12345'],
  ['bytes', 'bytes', 'AAEC'],
  ['date', 'date', '2026-09-06'],
  ['time', 'time', '12:34:56+08:00'],
  ['datetime', 'datetime', '2026-09-06T12:34:56+08:00'],
  ['uuid', 'uuid', 'e7cc3f52-319b-4cbb-8c6b-cd8ec2e18c13'],
  ['path', 'windows_path', 'C:\\data\\example.txt'],
  ['path', 'posix_path', '/data/example.txt'],
]
const encodedInputsOk = encodedInputCases.every(([declaration, kind, data]) => {
  const value = { $nmf_value:{ type:kind, data } }
  const specialized = parseTypedInput(formatTypedInput(value, declaration), declaration)
  const expected = ['int', 'decimal', 'bytes'].includes(declaration) ? value : data
  return JSON.stringify(specialized) === JSON.stringify(expected)
    && ['any', { type:'union', variants:[declaration, 'null'] }].every(type => (
      JSON.stringify(parseTypedInput(formatTypedInput(value, type), type)) === JSON.stringify(value)
    ))
})
const hugeIntegerText = '9'.repeat(400)
const exactJsonInputsOk = [
  ['{"large":9007199254740993,"empty":null,"flag":false,"finite":1e3,"text":"1e400"}', { large:{ $nmf_value:{ type:'int', data:'9007199254740993' } }, empty:null, flag:false, finite:1000, text:'1e400' }],
  [`{"huge":${hugeIntegerText}}`, { huge:{ $nmf_value:{ type:'int', data:hugeIntegerText } } }],
].every(([text, expected]) => JSON.stringify(parseTypedInput(text, 'any')) === JSON.stringify(expected))
  && ['1e400', '{"limit":-1e400}', '[1e400]', '[000009007199254740993]'].every(text => {
    try { parseTypedInput(text, 'any'); return false } catch { return true }
  })
const fullPayloadField = { key:'payload', scope:'event', path:[], type:'object', required:true, fullPayload:true }
const fullPayloadContext = buildPreparedTestContext([fullPayloadField], { payload:'{"count":9007199254740993}' })
const preparedJsonInputsOk = fullPayloadContext.event_payload.count.$nmf_value.data === '9007199254740993'
  && [fullPayloadField, { ...fullPayloadField, path:['value'], fullPayload:false }, { ...fullPayloadField, path:['value'], type:'array', fullPayload:false }].every(field => (
    ['1e400', '000009007199254740993'].every(number => {
      const text = field.type === 'array' ? `[${number}]` : `{"limit":${number}}`
      try { buildPreparedTestContext([field], { payload:text }); return false } catch (error) { return error.fieldKey === field.key }
    })
  ))
const ordinaryReference = { $ref:{ scope:'trigger', node:'t_full01', path:['matched_title'] } }
const ordinaryObjects = [
  { $literal:'business label', content:ordinaryReference },
  { $nmf_value:'business label', content:ordinaryReference },
  { $type:'business/name', data:ordinaryReference },
  { $type:'io.example.plugin/record@1', content:ordinaryReference },
]
const ordinaryObjectsOk = ordinaryObjects.every(value => (
  !isOpaqueValue(value) && collectReferences(value).length === 1
  && JSON.stringify(parseTypedInput(formatTypedInput(value, 'any'), 'any')) === JSON.stringify(value)
  && collectReferences({ $literal:value }).length === 0
)) && collectReferences({ $type:'io.example.plugin/record@1', data:ordinaryReference }).length === 0
const preparedTypesOk = preparedContext.event_payload.count === 12.5
  && preparedContext.event_payload.ready === true
  && preparedContext.trigger_payloads.t_full01.meta.source === 'test'
  && preparedContext.trigger_payloads.t_full01.meta.count.$nmf_value.data === '9007199254740993'
  && preparedContext.variable_values.v_precise01.$nmf_value.data === '9007199254740993'
  && preparedContext.step_outputs.a_nested01.rows[0]['名称'] === '条目'
  && unsafeContextRejected && !({}).polluted && encodedInputsOk && ordinaryObjectsOk && exactJsonInputsOk && preparedJsonInputsOk
console.log((preparedTypesOk?'PASS':'FAIL')+' - prepared test data follows output types and expands full payload references')
if (!preparedTypesOk) process.exitCode = 1

const objectCompatibilityCases = [
  [{ type:'object', additional_properties:'text' }, { type:'object', properties:{ count:'int' } }, false],
  [{ type:'object', additional_properties:'int' }, { type:'object', properties:{ count:'int' } }, true],
  [{ type:'object', additional_properties:'int' }, { type:'object', additional_properties:'text' }, false],
  [{ type:'object', properties:{ name:'text' }, additional_properties:false }, { type:'object', additional_properties:'int' }, false],
  [{ type:'object', additional_properties:false }, { type:'object', additional_properties:'int' }, true],
  [{ type:'object' }, { type:'object', additional_properties:false }, false],
]
const sharedIdentity = 'io.example.plugin/record@1'
const sharedCatalog = [{ id:sharedIdentity, binding:'shared', schema:{ type:'object', properties:{ count:'int' }, required:['count'] } }]
const sharedSources = [{ type:sharedIdentity, value:{ $ref:{ scope:'constant', node:'c_record01', path:[] } } }]
const sharedPathCases = [[['$type'], 'text', false], [['summary'], 'text', true], [['data', 'count'], 'int', false]]
const encodedEnumInteger = data => ({ $nmf_value:{ type:'int', data } })
const enumCompatibilityCases = [
  [[encodedEnumInteger('9007199254740993')], [encodedEnumInteger('9007199254740993')], true],
  [[encodedEnumInteger('9007199254740993')], [encodedEnumInteger('9007199254740994')], false],
  [[encodedEnumInteger('7')], [7], true],
  [[7], [encodedEnumInteger('7')], true],
  [[true], [1], false],
  [['7'], [encodedEnumInteger('7')], false],
  [[encodedEnumInteger('9007199254740993'), encodedEnumInteger('9007199254740994')], [encodedEnumInteger('9007199254740993')], false],
]
const objectPathsOk = ['toString', 'valueOf', 'hasOwnProperty'].every(key => {
  const extra = typeAtPath({ type:'object', properties:{}, additional_properties:'text' }, [key])
  const declared = typeAtPath({ type:'object', properties:{ [key]:'int' }, required:[key], additional_properties:false }, [key])
  if (extra.type.type !== 'text' || !extra.optional || declared.type.type !== 'int' || declared.optional) return false
  try { typeAtPath({ type:'object', properties:{}, additional_properties:false }, [key]); return false } catch { return true }
})
const invalidPaths = [[true], [-1], [1.5], [null], [{}], [[]], ['_private'], ['constructor'], ['prototype'], ['child', false]]
const invalidPathsRejected = ['any', { type:'object' }, { type:'union', variants:['any', 'text'] }].every(type => (
  invalidPaths.every(path => { try { typeAtPath(type, path); return false } catch { return true } })
)) && invalidPaths.every(path => { try { typeAtPath({ type:'array', items:'any' }, [0, ...path]); return false } catch { return true } })
const bindingTypesOk = objectCompatibilityCases.every(([source, target, expected]) => compatibleTypes(source, target) === expected)
  && objectPathsOk && invalidPathsRejected
  && [[], ['业务字段'], [0], ['业务字段', 0, '名称']].every(path => typeAtPath('any', path).type.type === 'any')
  && enumCompatibilityCases.every(([source, target, expected]) => compatibleTypes({ type:'int', enum:source }, { type:'int', enum:target }) === expected)
  && typeAtPath({ type:'object', additional_properties:'text' }, ['extra']).type.type === 'text'
  && sharedPathCases.every(([path, type, optional]) => {
    const selected = typeAtPath(sharedIdentity, path, sharedCatalog)
    const source = bindingSourceFor({ scope:'constant', node:'c_record01', path }, sharedSources, sharedCatalog)
    return selected.type.type === type && selected.optional === optional && source?.type.type === type
  })
console.log((bindingTypesOk?'PASS':'FAIL')+' - object and shared binding types follow their declared fields')
if (!bindingTypesOk) process.exitCode = 1

const partialSchema = {
  triggers: {},
  actions: {
    produce: { name:'生成数据', outputs:[{ name:'url', label:'链接', type:'string' }] },
    consume: { name:'打开链接', outputs:[{ name:'opened', label:'打开数量', type:'number' }] },
  },
}
const partialRule = sequentialRule([
  { binding_id:'a_source001', type:'produce', params:{} },
  { binding_id:'a_secret001', type:'set_variable', variable:'v_secret01', value:'测试凭据' },
  { binding_id:'a_count001', type:'set_variable', variable:'v_count001', value:42 },
  { binding_id:'a_target001', type:'consume', params:{ url:{ $ref:{ scope:'step', node:'a_source001', path:['url'] } }, secret:{ $ref:{ scope:'step', node:'a_secret001', path:['value'] } }, count:{ $ref:{ scope:'step', node:'a_count001', path:['value'] } } } },
], { variables:[{ id:'v_secret01', name:'凭据', value_type:'text', sensitive:true }, { id:'v_count001', name:'计数', value_type:'int' }] })
const partialFields = buildTestInputFields(partialRule, partialSchema, { startStepId:'a_target001' })
const secretOutputField = partialFields.find(field => field.node === 'a_secret001')
const countOutputField = partialFields.find(field => field.node === 'a_count001')
const partialContext = buildPreparedTestContext(partialFields, {
  [partialFields[0].key]:'https://example.com',
  [secretOutputField?.key]:'测试凭据',
  [countOutputField?.key]:'42',
})
const allPartialFields = buildAllTestInputFields(partialRule, partialSchema)
const partialInputsOk = partialFields.filter(field => field.scope === 'step').length === 3
  && partialFields[0].scope === 'step'
  && partialFields[0].node === 'a_source001'
  && partialContext.step_outputs.a_source001.url === 'https://example.com'
  && partialContext.step_outputs.a_count001.value === 42
  && secretOutputField?.sensitive === true && secretOutputField?.type === 'text'
  && allPartialFields.find(field => field.node === 'a_secret001')?.sensitive === true
  && actionOutputDefs(ruleActions(partialRule).find(node => node.binding_id === 'a_secret001'), partialSchema, partialRule)[0].sensitive === true
  && allPartialFields.some(field => field.scope === 'step')
console.log((partialInputsOk?'PASS':'FAIL')+' - partial test run collects skipped upstream action outputs')
if (!partialInputsOk) process.exitCode = 1

const settingsNav = [...document.querySelectorAll('.nav-item')].find(
  button => button.textContent.includes('设置'),
)
settingsNav?.click()
await new Promise(r => setTimeout(r, 50))
;[...document.querySelectorAll('.settings-root-list button')].find(
  button => button.textContent.includes('常规'),
)?.click()
await waitFor('input[aria-label="关闭后驻留后台"]')
const residentSwitch = () => document.querySelector('input[aria-label="关闭后驻留后台"]')
const residentDefaultOk = residentSwitch()?.checked === true
  && residentSwitch()?.disabled === false
  && mockResidentOnClose === true
console.log((residentDefaultOk?'PASS':'FAIL')+' - general settings keeps closing to the background on by default')
if (!residentDefaultOk) process.exitCode = 1

residentSwitch()?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.settings-root-list button')].find(
  button => button.textContent.includes('关于 NotmyFault'),
)?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.settings-root-list button')].find(
  button => button.textContent.includes('常规'),
)?.click()
await waitFor('input[aria-label="关闭后驻留后台"]')
const residentOffKept = residentSwitch()?.checked === false && mockResidentOnClose === false
console.log((residentOffKept?'PASS':'FAIL')+' - turning background residency off survives leaving the general page')
if (!residentOffKept) process.exitCode = 1

mockDashboardSettingsSaveFail = true
residentSwitch()?.click()
await new Promise(r => setTimeout(r, 30))
const residentFailureKeepsOldValue = residentSwitch()?.checked === false
  && mockResidentOnClose === false
  && document.querySelector('[role="alert"]')?.textContent.includes('设置文件写入失败')
console.log((residentFailureKeepsOldValue?'PASS':'FAIL')+' - a failed background save restores the switch and shows the error')
if (!residentFailureKeepsOldValue) process.exitCode = 1
mockDashboardSettingsSaveFail = false
residentSwitch()?.click()
await new Promise(r => setTimeout(r, 30))
const residentSwitchRestored = residentSwitch()?.checked === true
  && mockResidentOnClose === true
  && !document.querySelector('[role="alert"]')
console.log((residentSwitchRestored?'PASS':'FAIL')+' - the background switch saves again once saving works')
if (!residentSwitchRestored) process.exitCode = 1

mockConfigSecurity = {
  status:'tampered', reason:'配置签名无效', summary:{ rule_count:1, rules:[{
    name:'分支审批摘要', actions:[
      { type:'event_group', binding_id:'a_summaryif', high_risk:false, params:{} },
      { type:'run_powershell', binding_id:'a_summaryps', high_risk:true, params:{ command:'Write-Output branch-safe', secret:'***' } },
      { type:'launch_program', binding_id:'a_summarylaunch', high_risk:true, params:{ path:'nested-example.exe' } },
      { type:'action_group', binding_id:'a_summaryhandler', high_risk:false, params:{} },
      { type:'notify', binding_id:'a_summarynotify', parent:'a_summaryhandler', high_risk:false, params:{ message:'分支补救摘要' } },
    ],
  }] },
}
;[...document.querySelectorAll('.settings-root-list button')].find(
  button => button.textContent.includes('安全与权限'),
)?.click()
await new Promise(r => setTimeout(r, 50))
const securitySummaryDetails = document.querySelector('.config-security-rule-details')
const securitySummaryOk = securitySummaryDetails?.textContent.includes('节点 1')
  && securitySummaryDetails?.textContent.includes('节点 5 · 所属组 a_summaryhandler')
  && securitySummaryDetails?.textContent.includes('Write-Output branch-safe')
  && securitySummaryDetails?.textContent.includes('nested-example.exe')
  && securitySummaryDetails?.textContent.includes('分支补救摘要')
  && securitySummaryDetails?.textContent.includes('"secret":"***"')
  && securitySummaryDetails?.querySelectorAll('.chip-admin').length === 2
console.log((securitySummaryOk?'PASS':'FAIL')+' - security approval lists graph nodes with their groups and masked parameters')
if (!securitySummaryOk) process.exitCode = 1
mockConfigSecurity = { status:'ok', reason:'', summary:null }
;[...document.querySelectorAll('.settings-root-list button')].find(
  button => button.textContent.includes('关于 NotmyFault'),
)?.click()
await waitFor('.settings-capability-report')
const capabilitiesMovedToSettings = document.querySelector('.settings-capability-report')?.textContent.includes('audio.control')
  && document.querySelector('.settings-capability-report')?.textContent.includes('1 / 2 可用')
console.log((capabilitiesMovedToSettings?'PASS':'FAIL')+' - platform capability details live under settings about')
if (!capabilitiesMovedToSettings) process.exitCode = 1
document.querySelector('.settings-back')?.click()
await new Promise(r => setTimeout(r, 20))
;[...document.querySelectorAll('.settings-root-list button')].find(
  button => button.textContent.includes('AI 功能'),
)?.click()
await new Promise(r => setTimeout(r, 20))
;[...document.querySelectorAll('.ai-drafting-settings button')].find(
  button => button.textContent.includes('服务配置'),
)?.click()
await new Promise(r => setTimeout(r, 20))
const aiProvider = document.querySelector('.ai-drafting-settings select[name="ai-provider"]')
const aiProviderLabels = [...(aiProvider?.options || [])].map(option => option.textContent)
const aiProvidersOk = ['OpenAI', 'DeepSeek', 'Gemini', '通义千问', '智谱 GLM', 'Moonshot / Kimi']
  .every(label => aiProviderLabels.some(value => value.includes(label)))
const providerFormatMismatchIsCustom = aiProviderIdFor({
  endpoint_url: 'https://api.openai.com/v1',
  model: 'gpt-5.4',
  api_format: 'chat_completions',
}) === 'custom'
if (aiProvider) {
  aiProvider.value = 'openai'
  aiProvider.dispatchEvent(new window.Event('change', { bubbles:true }))
}
await new Promise(r => setTimeout(r, 20))
const providerPresetApplied = document.querySelector('.ai-drafting-settings input[name="ai-endpoint"]')?.value === 'https://api.openai.com/v1'
  && document.querySelector('.ai-drafting-settings input[name="ai-model"]')?.value === 'gpt-5.4'
  && document.querySelector('.ai-drafting-settings select[name="ai-api-format"]')?.value === 'responses'
  && document.querySelector('.ai-drafting-settings')?.textContent.includes('服务商 API 兼容地址')
console.log((aiProvidersOk && providerPresetApplied && providerFormatMismatchIsCustom?'PASS':'FAIL')+' - common AI provider preset fills and matches endpoint model and format')
if (!aiProvidersOk || !providerPresetApplied || !providerFormatMismatchIsCustom) process.exitCode = 1
const aiEndpoint = document.querySelector('.ai-drafting-settings input[name="ai-endpoint"]')
const aiModel = document.querySelector('.ai-drafting-settings input[name="ai-model"]')
if (aiEndpoint) { aiEndpoint.value = 'https://api.example.com/v1'; aiEndpoint.dispatchEvent(new window.Event('input', { bubbles:true })) }
if (aiModel) { aiModel.value = 'test-model'; aiModel.dispatchEvent(new window.Event('input', { bubbles:true })) }
;[...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.trim() === '保存')?.click()
await new Promise(r => setTimeout(r, 50))
const aiSettingsSavedWithoutKey = bridgeCalls.some(call => call.path === '/api/settings/ai-drafting'
  && call.method === 'PUT' && call.data?.enabled === true && !('api_key' in call.data))
document.querySelector('.settings-back')?.click()
await new Promise(r => setTimeout(r, 20))
;[...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.includes('API 密钥'))?.click()
await new Promise(r => setTimeout(r, 20))
;[...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.includes('添加 API 密钥'))?.click()
await new Promise(r => setTimeout(r, 20))
const aiKeyInput = document.querySelector('.ai-drafting-settings input[type="password"]')
const testApiKey = 'saved-key-for-mount-test'
const aiKeyPersistenceStart = bridgeCalls.length
if (aiKeyInput) {
  aiKeyInput.value = testApiKey
  aiKeyInput.dispatchEvent(new window.Event('input', { bubbles:true }))
}
await new Promise(r => setTimeout(r, 20))
;[...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.includes('保存 API 密钥'))?.click()
await new Promise(r => setTimeout(r, 50))
const aiKeyPersistenceCalls = bridgeCalls.slice(aiKeyPersistenceStart)
const secretSentOnlyToKeySaveEndpoint = aiKeyPersistenceCalls.every(call => (
  !JSON.stringify(call.data || {}).includes(testApiKey)
  || (call.path === '/api/settings/ai-drafting/api-key' && call.method === 'PUT')
))
const savedKeyStatusRenders = document.querySelector('.settings-key-status.is-saved')?.textContent.includes('已保存')
const savedKeyInputIsHidden = !document.querySelector('.ai-drafting-settings input[type="password"]')
  && [...document.querySelectorAll('.ai-drafting-settings button')].some(button => button.textContent.includes('更改 API 密钥'))
const keyPersistenceHasNoRuleOrPluginEffects = !aiKeyPersistenceCalls.some(call => (
  /^\/api\/(?:rules|plugins)(?:\/|$)/.test(call.path)
))
const aiKeySavedSecurely = aiSettingsSavedWithoutKey
  && secretSentOnlyToKeySaveEndpoint
  && savedKeyStatusRenders
  && savedKeyInputIsHidden
  && keyPersistenceHasNoRuleOrPluginEffects
console.log((aiKeySavedSecurely?'PASS':'FAIL')+' - saved AI keys show a green state and hide the editor until changed')
if (!aiKeySavedSecurely) process.exitCode = 1
;[...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.includes('更改 API 密钥'))?.click()
await new Promise(r => setTimeout(r, 20))
const unsavedApiKey = 'leave-settings-without-saving'
const unsavedKeyInput = document.querySelector('.ai-drafting-settings input[type="password"]')
if (unsavedKeyInput) {
  unsavedKeyInput.value = unsavedApiKey
  unsavedKeyInput.dispatchEvent(new window.Event('input', { bubbles:true }))
}
document.querySelector('.settings-back')?.click()
await new Promise(r => setTimeout(r, 20))
document.querySelector('.settings-back')?.click()
await new Promise(r => setTimeout(r, 20))

rulesNav?.click()
await new Promise(r => setTimeout(r, 50))
const editorKeptAcrossPages = document.querySelector('.rule-title-capsule')?.textContent.includes('挂载测试规则')
console.log((editorKeptAcrossPages?'PASS':'FAIL')+' - switching to settings and back keeps the open rule editor')
if (!editorKeptAcrossPages) process.exitCode = 1
document.querySelector('.rule-back-btn')?.click()
const keptEditorLeavePrompt = await waitFor(() => {
  const dialog = document.querySelector('.app-dialog')
  return dialog?.textContent.includes('要放弃这些修改吗？') ? dialog : null
}, 300)
;[...(keptEditorLeavePrompt?.querySelectorAll('button') || [])].find(button => button.textContent.trim() === '放弃')?.click()
await waitFor('.rules-library')
;[...document.querySelectorAll('.rules-library button')].find(
  button => button.textContent.includes('创建自动化'),
)?.click()
await new Promise(r => setTimeout(r, 50))
;[...document.querySelectorAll('.automation-create-panel button')].find(
  button => button.textContent.includes('AI 起草'),
)?.click()
await new Promise(r => setTimeout(r, 80))
const aiChatStart = aiDraftCalls.length
const longTriggerName = '定时：在连续多个条件满足后仍需完整显示的中文触发标签'
const longActionName = '显示通知：包含较长说明且不应省略或截断的中文动作标签'
const originalTriggerName = T.time_schedule.name
const originalActionName = A.notify.name
T.time_schedule.name = longTriggerName
A.notify.name = longActionName
mockAiDraftDelay = 120
async function sendNaturalDraft(message) {
  const composer = document.querySelector('#natural-draft-description')
  if (!composer) return
  composer.value = message
  composer.dispatchEvent(new window.Event('input', { bubbles:true }))
  await new Promise(r => setTimeout(r, 20))
  ;[...document.querySelectorAll('.ai-composer button')].find(
    button => (button.title || '').includes('发送'),
  )?.click()
}

await sendNaturalDraft('每天九点提醒我检查日报')
await new Promise(r => setTimeout(r, 155))
mockAiDraftDelay = 0
const firstAiTurn = aiDraftCalls[aiChatStart]
const firstTurnPreservesHistory = firstAiTurn?.messages?.length === 1
  && firstAiTurn.messages[0]?.role === 'user'
  && firstAiTurn.messages[0]?.content === '每天九点提醒我检查日报'
  && !('consent' in firstAiTurn)
  && !('api_key' in firstAiTurn)
  && !JSON.stringify(firstAiTurn).includes(unsavedApiKey)
  && document.querySelector('.natural-draft-conversation')?.textContent.includes('请补充提醒的具体内容。')

mockAiDraftResultType = 'rule_draft'
await sendNaturalDraft('通知内容写成今天的日报')
await new Promise(r => setTimeout(r, 50))
const secondAiTurn = aiDraftCalls[aiChatStart + 1]
const secondTurnPreservesHistory = secondAiTurn?.messages?.length === 3
  && secondAiTurn.messages.map(message => message.role + ':' + message.content).join('|') === [
    'user:每天九点提醒我检查日报',
    'assistant:**请补充**提醒的具体内容。',
    'user:通知内容写成今天的日报',
  ].join('|')
  && !('consent' in secondAiTurn)
  && !('api_key' in secondAiTurn)
  && !secondAiTurn.messages.some(message => message.content.includes('正在检查可用条件。'))
const ruleCard = document.querySelector('.ai-rule-card')
;[...(ruleCard?.querySelectorAll('button') || [])].find(button => button.textContent.includes('查看参数'))?.click()
await new Promise(r => setTimeout(r, 20))
const rulePreviewCardOk = !!ruleCard
  && ruleCard.textContent.includes('候选规则')
  && ruleCard.textContent.includes('2 个节点')
  && ruleCard.textContent.includes(longTriggerName)
  && ruleCard.textContent.includes(longActionName)
  && ruleCard.querySelectorAll('.ai-mini-node').length === 2
  && ruleCard.textContent.includes('***')
  && !ruleCard.textContent.includes('ai-preview-secret')
  && !![...(ruleCard?.querySelectorAll('button') || [])].find(b => b.textContent.includes('应用到编辑器'))
const aiDraftPreviewOk = rulePreviewCardOk
  && firstTurnPreservesHistory
  && secondTurnPreservesHistory
console.log((aiDraftPreviewOk?'PASS':'FAIL')+' - AI drafting preserves history and masks sensitive rule parameters')
if (!aiDraftPreviewOk) {
  console.error(JSON.stringify({ firstAiTurn, secondAiTurn, rulePreviewCardOk }))
  process.exitCode = 1
}
T.time_schedule.name = originalTriggerName
A.notify.name = originalActionName
requireEarlyApproval = true
earlyApprovalAttempts.length = 0
;[...(ruleCard?.querySelectorAll('button') || [])].find(
  button => button.textContent.includes('应用到编辑器'),
)?.click()
await new Promise(r => setTimeout(r, 60))
const aiDraftNeedsApproval = document.querySelector('.app-dialog')?.textContent.includes('确认后才会打开规则编辑器')
const aiApprovalInput = document.querySelector('.app-dialog-password')
if (aiApprovalInput) {
  aiApprovalInput.value = 'dashboard-secret'
  aiApprovalInput.dispatchEvent(new window.Event('input', { bubbles:true }))
  await new Promise(r => setTimeout(r, 10))
  document.querySelector('.app-dialog .btn-filled')?.click()
}
await new Promise(r => setTimeout(r, 60))
requireEarlyApproval = false
const aiDraftReviewOnlyOk = document.querySelector('.rule-title-capsule')?.textContent.includes('AI 候选草稿')
  && savedRulesPayload?.[0]?.name !== 'AI 候选草稿'
  && aiDraftNeedsApproval
  && earlyApprovalAttempts.join('|') === '|dashboard-secret'
console.log((aiDraftReviewOnlyOk?'PASS':'FAIL')+' - rule drafts open the editor only after admin approval')
if (!aiDraftReviewOnlyOk) {
  console.error(JSON.stringify({ earlyApprovalAttempts, aiDraftNeedsApproval, savedRulesPayload }))
  process.exitCode = 1
}

mockAiDraftError = 'AI 模拟错误：请稍后重试'
await sendNaturalDraft('继续说明这个草稿')
const retryButton = await waitFor('.ai-error-retry:not(:disabled)')
if (!retryButton) throw new Error('AI 错误提示未就绪')
const failedTurn = aiDraftCalls.at(-1)
const requestHasNoRemovedPluginFields = !('consent' in failedTurn)
const visibleErrorMessages = [...document.querySelectorAll('.natural-draft-conversation .ai-message')]
  .filter(message => message.textContent.includes(mockAiDraftError))
const errorCallCount = aiDraftCalls.length
retryButton.click()
const retryFinished = await waitFor(() => (
  !retryButton.isConnected && document.querySelector('.ai-error-retry:not(:disabled)')
))
if (!retryFinished) throw new Error('AI 重试后的错误提示未就绪')
const retryTurn = aiDraftCalls.at(-1)
const errorRetryKeepsOneRequest = aiDraftCalls.length === errorCallCount + 1
  && retryTurn?.messages?.at(-1)?.content === '继续说明这个草稿'
  && retryTurn.messages.filter(message => message.content === '继续说明这个草稿').length === 1
const errorAnnouncedOnce = visibleErrorMessages.length === 1
  && document.querySelectorAll('.ai-error[role="alert"]').length === 1
  && errorRetryKeepsOneRequest
await new Promise(r => setTimeout(r, 550))
const savedConversation = JSON.parse(window.sessionStorage.getItem('nmf_ai_conversation') || '[]')
const conversationPersistsAfterRetry = savedConversation.length > 0
  && savedConversation.at(-1)?.error === true
  && savedConversation.at(-1)?.retryPrompt === '继续说明这个草稿'
  && savedConversation.every(message => !('reasoning' in message))
  && savedConversation.some(message => message.result?.result_type === 'rule_draft')
  && !window.localStorage.getItem('nmf_ai_conversation')
console.log((requestHasNoRemovedPluginFields && errorAnnouncedOnce && conversationPersistsAfterRetry?'PASS':'FAIL')+' - AI errors can be retried without removed plugin fields')
if (!requestHasNoRemovedPluginFields || !errorAnnouncedOnce || !conversationPersistsAfterRetry) {
  console.error(JSON.stringify({ failedTurn, visibleErrorMessages:visibleErrorMessages.length, retryTurn, savedConversation }))
  process.exitCode = 1
}
mockAiDraftError = ''
mockAiStreamMode = 'stalled'
await sendNaturalDraft('这条流我想停止')
await new Promise(r => setTimeout(r, 30))
const stopDraftButton = [...document.querySelectorAll('.ai-composer button')].find(
  button => (button.title || '').includes('停止'),
)
stopDraftButton?.click()
await new Promise(r => setTimeout(r, 30))
const stoppedLabels = [...document.querySelectorAll('.ai-message')]
  .filter(element => element.textContent.includes('已停止'))
const abortStaysQuiet = stoppedLabels.length === 1
  && document.activeElement === document.querySelector('#natural-draft-description')
  && ![...document.querySelectorAll('.ai-message')].some(message => (
    message.textContent.includes('连接已中断') || message.textContent.includes('草稿服务暂时不可用')
  ))
console.log((abortStaysQuiet ? 'PASS' : 'FAIL') + ' - stopping an AI stream returns to idle without an error turn')
if (!abortStaysQuiet) process.exitCode = 1
mockAiStreamMode = 'normal'
mockAiDraftResultType = 'rule_draft'


await sendNaturalDraft('再补一个每天下班提醒')
await new Promise(r => setTimeout(r, 50))
const resumedAiTurn = aiDraftCalls.at(-1)
const failedAndStoppedTurnsStayOutOfHistory = !resumedAiTurn?.messages?.some(message => (
  message.content === '继续说明这个草稿' || message.content === '这条流我想停止'
))
document.querySelector('.ai-editor-panel-head button[title="新对话"]')?.click()
await new Promise(r => setTimeout(r, 30))
const resetUsesAppDialog = !!document.querySelector('.app-dialog')?.textContent.includes('清空当前对话')
;[...document.querySelectorAll('.app-dialog .btn-filled')].find(
  button => button.textContent.includes('清空'),
)?.click()
await new Promise(r => setTimeout(r, 40))
const newConversationResetsToWelcome = !document.querySelector('.natural-draft-conversation')
  && [...document.querySelectorAll('.ai-empty-chip')].length === 2
  && !document.querySelector('.ai-rule-card')
  && !window.sessionStorage.getItem('nmf_ai_conversation')
const historyAndResetOk = failedAndStoppedTurnsStayOutOfHistory
  && resetUsesAppDialog
  && newConversationResetsToWelcome
console.log((historyAndResetOk?'PASS':'FAIL')+' - failed turns stay out of history and clearing removes session data')
if (!historyAndResetOk) {
  console.error(JSON.stringify({ failedAndStoppedTurnsStayOutOfHistory, resetUsesAppDialog, newConversationResetsToWelcome }))
  process.exitCode = 1
}

const aiKeyDeleteStart = bridgeCalls.length
if (!settingsNav) throw new Error('Settings navigation is missing before AI key deletion')
settingsNav.click()
const aiSettingsButton = await waitFor(() => [...document.querySelectorAll('.settings-root-list button')].find(button => button.textContent.includes('AI 功能')))
if (!aiSettingsButton) throw new Error('AI settings button did not appear')
aiSettingsButton.click()
const apiKeySettingsButton = await waitFor(() => [...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.includes('API 密钥')))
if (!apiKeySettingsButton) throw new Error('API key settings button did not appear')
apiKeySettingsButton.click()
const deleteApiKeyButton = await waitFor(() => [...document.querySelectorAll('.ai-drafting-settings button')].find(button => button.textContent.includes('删除 API 密钥')))
if (!deleteApiKeyButton) throw new Error('Saved API key delete button did not appear')
deleteApiKeyButton.click()
await waitFor(() => bridgeCalls.slice(aiKeyDeleteStart).some(call => call.path === '/api/settings/ai-drafting/api-key' && call.method === 'DELETE') && document.querySelector('.settings-key-status')?.textContent.includes('未设置'))
const aiKeyDeleteCalls = bridgeCalls.slice(aiKeyDeleteStart)
const savedKeyDeleted = aiKeyDeleteCalls.some(call => (
  call.path === '/api/settings/ai-drafting/api-key' && call.method === 'DELETE'
)) && document.querySelector('.settings-key-status')?.textContent.includes('未设置')
const keyDeleteHasNoRuleOrPluginEffects = !aiKeyDeleteCalls.some(call => (
  /^\/api\/(?:rules|plugins)(?:\/|$)/.test(call.path)
))
console.log((savedKeyDeleted && keyDeleteHasNoRuleOrPluginEffects?'PASS':'FAIL')+' - deleting a saved AI key updates status without rule or plugin side effects')
if (!savedKeyDeleted || !keyDeleteHasNoRuleOrPluginEffects) process.exitCode = 1
await openRuleLibrary()
;[...document.querySelectorAll('.rules-library button')].find(button => button.textContent.includes('创建自动化'))?.click()
await new Promise(r => setTimeout(r, 50))
requireEarlyApproval = true
earlyApprovalAttempts.length = 0
openQuickCreate()?.click()
await new Promise(r => setTimeout(r, 50))
;[...document.querySelectorAll('.quick-create-option')].find(button => button.textContent.includes('定时'))?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.quick-create-option')].find(button => button.textContent.includes('关闭电脑'))?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.quick-create-foot button')].find(button => button.textContent.includes('在编辑器中继续'))?.click()
await new Promise(r => setTimeout(r, 50))
const earlyApprovalBlocksEditor = document.querySelector('.app-dialog')?.textContent.includes('确认后才会打开规则编辑器')
  && !document.querySelector('.rule-title-capsule')
let earlyPasswordInput = document.querySelector('.app-dialog-password')
if (earlyPasswordInput) {
  earlyPasswordInput.value = 'wrong-secret'
  earlyPasswordInput.dispatchEvent(new window.Event('input', { bubbles:true }))
  await new Promise(r => setTimeout(r, 10))
  document.querySelector('.app-dialog .btn-filled')?.click()
}
await new Promise(r => setTimeout(r, 40))
const earlyApprovalRejectsWrongKey = document.querySelector('.app-dialog .test-field-error')?.textContent.includes('私钥密码错误')
earlyPasswordInput = document.querySelector('.app-dialog-password')
if (earlyPasswordInput) {
  earlyPasswordInput.value = 'dashboard-secret'
  earlyPasswordInput.dispatchEvent(new window.Event('input', { bubbles:true }))
  await new Promise(r => setTimeout(r, 10))
  document.querySelector('.app-dialog .btn-filled')?.click()
}
await new Promise(r => setTimeout(r, 60))
const earlyApprovalOpensEditor = earlyApprovalAttempts.join('|') === '|wrong-secret|dashboard-secret'
  && document.querySelector('.rule-title-capsule')?.textContent.includes('定时后关闭电脑')
const newQuickDraftCanSaveImmediately = [...document.querySelectorAll('.rule-editor-actions button')]
  .find(button => button.textContent.includes('保存规则'))?.disabled === false
console.log((newQuickDraftCanSaveImmediately?'PASS':'FAIL')+' - a new quick draft can be saved without a prior edit')
if (!newQuickDraftCanSaveImmediately) process.exitCode = 1
console.log((earlyApprovalBlocksEditor && earlyApprovalRejectsWrongKey && earlyApprovalOpensEditor?'PASS':'FAIL')+' - high-risk quick drafts require a real key approval before the editor')
if (!earlyApprovalBlocksEditor || !earlyApprovalRejectsWrongKey || !earlyApprovalOpensEditor) {
  console.error(JSON.stringify({ earlyApprovalAttempts, earlyApprovalBlocksEditor, earlyApprovalRejectsWrongKey, earlyApprovalOpensEditor, quickDialog:document.querySelector('.quick-create-dialog')?.textContent, dialog:document.querySelector('.app-dialog')?.textContent }))
  process.exitCode = 1
}
// 创建时验证通过的密码要在保存时复用，不再弹第二遍。
const saveCallsBefore = saveConfigCalls.length
document.querySelector('.rule-title-edit')?.click()
await new Promise(r => setTimeout(r, 20))
const earlyDraftNameInput = document.querySelector('.rule-title-capsule input')
earlyDraftNameInput.value = '定时后关闭电脑（测试）'
earlyDraftNameInput.dispatchEvent(new window.Event('input', { bubbles: true }))
await new Promise(r => setTimeout(r, 350))
;[...document.querySelectorAll('.rule-editor-actions button')].find(
  button => button.textContent.includes('保存规则'),
)?.click()
await new Promise(r => setTimeout(r, 100))
const approvedSaveOk = saveConfigCalls.length === saveCallsBefore + 1
  && saveConfigCalls[saveConfigCalls.length - 1]?.password === 'dashboard-secret'
  && !document.querySelector('.app-dialog-password')
console.log((approvedSaveOk?'PASS':'FAIL')+' - early-approved admin draft saves with the verified password and no second prompt')
if (!approvedSaveOk) {
  console.error(JSON.stringify({ saveConfigCalls: saveConfigCalls.map(call => call.password), dialog:document.querySelector('.app-dialog')?.textContent }))
  process.exitCode = 1
}
// 删掉这条为验证保存而建的规则，让后面的删除末条测试仍从一条规则开始。
document.querySelector('.rule-back-btn')?.click()
await new Promise(r => setTimeout(r, 50))
document.querySelector('.rule-library-row .icon-btn-danger')?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.app-dialog button')].find(button => button.textContent.trim() === '删除')?.click()
await new Promise(r => setTimeout(r, 80))

additionalRuns = ['queued', 'timed_out', 'dropped', 'toString', 'running', 'succeeded', 'recovered'].map((status, index) => ({
  run_id:`run_status_${index}`, rule_name:`状态测试 ${status}`, event_type:'manual', status,
  started_at:1723000000, finished_at:['timed_out', 'dropped', 'succeeded', 'recovered'].includes(status) ? 1723000000.2 : null,
  duration_ms:['timed_out', 'dropped', 'succeeded', 'recovered'].includes(status) ? 200 : null,
  action_count:0, steps:status === 'recovered' ? [{ step_id:'a_failedoriginal', action_type:'notify', status:'failed', error:'动作失败', recovery:{ group_id:'a_recoverygroup', status:'succeeded' } }] : status === 'succeeded' ? [{ step_id:'a_loggedgroup', action_type:'event_group', status:'succeeded', branch:'b_chosen01', evaluated_branches:[{ branch_id:'b_false001', result:false, predicates:[{ node_id:'a_checked01', op:'eq', result:false }] }, { branch_id:'b_chosen01', result:true, predicates:[{ node_id:'a_checked02', op:'event_occurred', result:true }] }] }] : [],
}))
await openRuleLibrary()
;[...document.querySelectorAll('.automation-section-tabs button')].find(
  button => button.textContent.includes('运行记录'),
)?.click()
await waitFor(() => document.querySelectorAll('.run-card').length === 8)
const runLabels = [...document.querySelectorAll('.run-card .run-status-label')].map(label => label.textContent)
const runLabelsOk = runLabels.join('|') === '失败|排队中|已超时|已丢弃|未知状态|运行中|成功|已补救'
const runSummaryOk = [...document.querySelectorAll('.run-summary-card strong')].map(value => value.textContent).join('|') === '8|1|1|2|1|2'
let runFiltersOk = true
for (const [filter, expected] of [['succeeded', 1], ['recovered', 1], ['failed', 2], ['cancelled', 1], ['pending', 2]]) {
  document.querySelector(`.run-summary-card.${filter}`)?.click()
  await pause(20)
  runFiltersOk &&= document.querySelectorAll('.run-card').length === expected
}
document.querySelector('.run-summary-card')?.click()
await pause(20)
runFiltersOk &&= document.querySelectorAll('.run-card').length === 8
console.log((runLabelsOk && runSummaryOk && runFiltersOk ? 'PASS' : 'FAIL') + ' - 运行记录按新状态显示、统计和筛选，未知状态不显示运行中')
if (!runLabelsOk || !runSummaryOk || !runFiltersOk) process.exitCode = 1
const recoveredRunCard = [...document.querySelectorAll('.run-card')].find(card => card.textContent.includes('状态测试 recovered'))
recoveredRunCard?.querySelector('.run-card-main')?.click()
await pause(20)
const recoveryDetailsOk = recoveredRunCard?.querySelector('.run-step.failed')?.textContent.includes('补救完成')
  && recoveredRunCard.textContent.includes('动作失败')
console.log((recoveryDetailsOk ? 'PASS' : 'FAIL') + ' - 已补救记录保留原步骤失败并显示补救完成')
if (!recoveryDetailsOk) process.exitCode = 1
recoveredRunCard?.querySelector('.run-card-main')?.click()
await pause(20)
const evaluatedRunCard = [...document.querySelectorAll('.run-card')].find(card => card.textContent.includes('状态测试 succeeded'))
evaluatedRunCard?.querySelector('.run-card-main')?.click()
const evaluatedDetails = await waitFor('.run-condition-results')
const loggedEvaluationsOk = evaluatedDetails?.textContent.includes('IF · 不成立')
  && evaluatedDetails.textContent.includes('ELIF 1 · 成立')
  && evaluatedDetails.querySelectorAll('.run-condition-predicate').length === 2
  && evaluatedDetails.textContent.includes('a_checked01')
  && !evaluatedDetails.textContent.includes('ELSE')
console.log((loggedEvaluationsOk ? 'PASS' : 'FAIL') + ' - event group history shows only branches and predicates actually evaluated')
if (!loggedEvaluationsOk) process.exitCode = 1
evaluatedRunCard?.querySelector('.run-card-main')?.click()
await pause(20)
document.querySelector('.run-export-btn')?.click()
await new Promise(r => setTimeout(r, 20))
const runExportConfirmOk = document.querySelector('.app-dialog')?.textContent.includes('不包含触发输入、动作参数、动作返回值或测试期望值')
document.querySelector('.app-dialog .btn-filled')?.click()
await new Promise(r => setTimeout(r, 20))
const runExportDownloadOk = exportedRunBlob?.type === 'application/json;charset=utf-8'
  && exportedRunBlob.size > 0
  && /^NotmyFault-run-diagnostics-\d{8}-\d{6}\.json$/.test(exportedRunFileName)
console.log((runExportConfirmOk && runExportDownloadOk?'PASS':'FAIL')+' - run center confirms and downloads a redacted export')
if (!runExportConfirmOk || !runExportDownloadOk) process.exitCode = 1
document.querySelector('.run-card-main')?.click()
await new Promise(r => setTimeout(r, 20))
document.querySelector('.run-step-open')?.click()
await new Promise(r => setTimeout(r, 80))
const failureSettings = document.querySelector('.node-inspector .action-failure-settings')
const failurePolicySelect = failureSettings?.querySelector('.action-failure-policy select')
failurePolicySelect.value = 'continue'
failurePolicySelect.dispatchEvent(new window.Event('change', { bubbles:true }))
const retrySelect = failureSettings?.querySelector('.action-retry-settings select')
retrySelect.value = '2'
retrySelect.dispatchEvent(new window.Event('change', { bubbles:true }))
await new Promise(r => setTimeout(r, 30))
const retryDelayInput = failureSettings?.querySelector('.action-delay-field input')
retryDelayInput.value = '3'
retryDelayInput.dispatchEvent(new window.Event('input', { bubbles:true }))
const retryBackoffSelect = [...failureSettings.querySelectorAll('.action-retry-body select')].at(-1)
retryBackoffSelect.value = 'exponential'
retryBackoffSelect.dispatchEvent(new window.Event('change', { bubbles:true }))
await new Promise(r => setTimeout(r, 30))
const actionFailureSettingsOk = failureSettings?.textContent.includes('停止本次运行')
  && failureSettings.textContent.includes('继续原动作的正常后继')
  && failureSettings.textContent.includes('重试可能重复发通知、写文件或启动程序')
  && failureSettings.textContent.includes('插件没有提供安全停止能力')
  && failurePolicySelect.value === 'continue' && retrySelect.value === '2'
console.log((actionFailureSettingsOk?'PASS':'FAIL')+' - action editor exposes stop, continue and retry settings')
if (!actionFailureSettingsOk) process.exitCode = 1

const createRecovery = [...failureSettings.querySelectorAll('button')].find(button => button.textContent.includes('创建补救动作组'))
createRecovery?.click()
await pause(350)
const recoveryFrame = document.querySelector('.graph-node-action_group')
const failureBranchOk = !!recoveryFrame && [...document.querySelectorAll('.node-link-label')].some(label => label.textContent === '失败补救')
  && document.querySelector('.node-inspector')?.textContent.includes('失败补救')
console.log((failureBranchOk?'PASS':'FAIL')+' - failure outlet creates an ordinary editable action group')
if (!failureBranchOk) process.exitCode = 1
const deletePhases = []
recoveryFrame?.querySelector('button[aria-label="删除节点"]')?.click()
await pause(350)
let canvasDeleteOk = !document.querySelector('.graph-node-action_group') && document.querySelectorAll('.graph-node-action').length === 1
document.querySelector('.rule-history-actions button:first-child')?.click()
await pause(350)
canvasDeleteOk &&= !!document.querySelector('.graph-node-action_group')
document.querySelector('.graph-node-action')?.dispatchEvent(new window.MouseEvent('contextmenu', { bubbles:true, cancelable:true, button:2 }))
await pause(30)
;[...document.querySelectorAll('.node-inspector-body > .inspector-action-row button')].find(button => button.textContent.includes('复制'))?.click()
await pause(350)
canvasDeleteOk &&= document.querySelectorAll('.graph-node-action').length === 2
const copiedActionNode = [...document.querySelectorAll('.graph-node-action')].at(-1)
copiedActionNode?.focus()
copiedActionNode?.dispatchEvent(new window.KeyboardEvent('keydown', { key:'Delete', bubbles:true, cancelable:true }))
await pause(350)
canvasDeleteOk &&= document.querySelectorAll('.graph-node-action').length === 1 && !!document.querySelector('.graph-node-action_group')
console.log((canvasDeleteOk?'PASS':'FAIL')+' - canvas delete, undo and copy preserve native recovery groups')
if (!canvasDeleteOk) process.exitCode = 1

if (!document.querySelector('.graph-node-trigger')) document.querySelector('.graph-node-event_group .group-toggle')?.click()
await pause(350)
document.querySelector('.graph-node-trigger')?.click()
await pause(30)
const occurrenceSelect = document.querySelector('select[aria-label="事件发生条件"]')
occurrenceSelect.value = 'absent'; occurrenceSelect.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(30)
const absenceEditorOk = document.querySelector('.node-inspector')?.textContent.includes('连续未发生时长')
  && document.querySelector('.node-inspector')?.textContent.includes('连续时长不足时判为不成立')
  && !document.querySelector('.event-activation-editor')
console.log((absenceEditorOk?'PASS':'FAIL')+' - trigger settings expose absence duration and immediate false for incomplete windows')
if (!absenceEditorOk) process.exitCode = 1
const repeatSelect = [...document.querySelectorAll('.node-inspector select')].find(select => [...select.options].some(option => option.value === 'every_window'))
repeatSelect.value = 'every_window'; repeatSelect.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(30)
const conditionPoliciesOk = repeatSelect.value === 'every_window'
console.log((conditionPoliciesOk?'PASS':'FAIL')+' - absence trigger retains repeated window settings')
if (!conditionPoliciesOk) process.exitCode = 1
occurrenceSelect.value = 'occurred'; occurrenceSelect.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(30)

// 私有数据参数只显示插件编辑入口。
await new Promise(r => setTimeout(r, 30))
await canvasOperation([...document.querySelectorAll('.graph-node-action')].at(-1), '创建动作')
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.plugin-picker-item')].find(
  button => button.textContent.includes('宏录制动作'),
)?.click()
await new Promise(r => setTimeout(r, 40))
;[...document.querySelectorAll('.graph-node-action')].at(-1)?.click()
await new Promise(r => setTimeout(r, 30))
const macroCaptureButton = [...document.querySelectorAll('.plugin-data-field button')].find(
  button => button.textContent.includes('录制操作宏'),
)
macroCaptureButton?.click()
await new Promise(r => setTimeout(r, 50))
const macroFrame = document.querySelector('.extension-page-frame')
const macroFullPageOpen = !!document.querySelector('body > .extension-page-layer')
  && document.querySelector('.extension-page-head button')?.title.includes('Esc')
if (macroFrame?.contentWindow) {
  window.dispatchEvent(new window.MessageEvent('message', {
    source: macroFrame.contentWindow,
    data: {
      source:'notmyfault:extension-view', type:'invoke', request_id:'record-1',
      command:'start_recording', payload:{ append:true, minimize_window:true },
    },
  }))
  await new Promise(r => setTimeout(r, 30))
  failNextExtensionClose = true
  window.dispatchEvent(new window.MessageEvent('message', {
    source: macroFrame.contentWindow,
    data: {
      source:'notmyfault:extension-view', type:'invoke', request_id:'commit-1',
      command:'commit_macro', payload:{ steps:[{ selector:{ display:{ control:'保存' } }, operation:'invoke' }] },
    },
  }))
}
await new Promise(r => setTimeout(r, 50))
const extensionClosesAfterCleanupFailure = !document.querySelector('body > .extension-page-layer')
  && document.querySelector('.snackbar')?.textContent.includes('会话清理失败')
const macroCaptured = bridgeCalls.some(call => (
  call.path === '/api/plugins/macro_run/extensions/commands/start_recording/invoke'
  && call.data?.session_id === 's_macro'
)) && bridgeCalls.some(call => (
  call.path === '/api/plugins/macro_run/extensions/commands/commit_macro/invoke'
  && call.data?.session_id === 's_macro'
)) && windowStateCalls.includes('minimize')
  && document.querySelector('.plugin-data-field')?.textContent.includes('1 个操作宏 · 1 步')
const macroPageSource = macroFrame?.getAttribute('srcdoc') || ''
const macroPageOk = macroPageSource.includes('操作宏插件页面')
  && macroPageSource.includes('Content-Security-Policy')
  && macroPageSource.includes("connect-src 'none'")
console.log((macroCaptured && macroPageOk && macroFullPageOpen?'PASS':'FAIL')+' - private macro data is edited through the full-page plugin extension view')
if (!macroCaptured || !macroPageOk || !macroFullPageOpen) process.exitCode = 1
console.log((extensionClosesAfterCleanupFailure?'PASS':'FAIL')+' - extension view closes after session cleanup fails and reports the error')
if (!extensionClosesAfterCleanupFailure) process.exitCode = 1

await pause(350)
const viewport = document.querySelector('.node-canvas-viewport')
viewport.dispatchEvent(new window.MouseEvent('contextmenu', { bubbles:true, cancelable:true, button:2, clientX:500, clientY:400 }))
await pause(30)
;[...document.querySelectorAll('.canvas-context-menu button')].find(button => button.textContent.includes('创建 IF 事件组'))?.click()
await pause(350)
const eventCard = [...document.querySelectorAll('.graph-node-event_group')].at(-1)
eventCard?.querySelector('.group-toggle')?.click()
await pause(350)
const branchLabels = [...eventCard.querySelectorAll('.graph-branch-label')]
const branchSettingsOk = branchLabels.map(label => label.textContent.trim()).join('|') === 'IF|ELIF 1|ELSE'
  && !document.querySelector(`[data-node-id^="gate-${eventCard.dataset.nodeId.slice('action-'.length)}-"]`)
const triggerDirectChoice = eventCard.querySelectorAll('.control-input[data-control-port]').length === 2
  && !eventCard.querySelector('[aria-label="ELSE 条件"]')
branchLabels[1]?.click(); await pause(30)
const branchSettingsOpen = document.querySelector('.node-inspector')?.textContent.includes('出口名称')
  && document.querySelector('.node-inspector input[aria-label="分支条件取反"]')
document.querySelector('.node-inspector-close')?.click(); await pause(350)
const inlineGroupOk = !!document.querySelector('.graph-node-event_group.graph-group-frame')
  && !document.querySelector('[data-node-id^="dispatch-"]') && !document.querySelector('.subflow-navigation')
console.log((branchSettingsOk && triggerDirectChoice && inlineGroupOk && branchSettingsOpen?'PASS':'FAIL')+' - IF groups connect conditions directly to ports and open branch settings without extra cards')
if (!branchSettingsOk || !triggerDirectChoice || !inlineGroupOk || !branchSettingsOpen) { console.error({branchSettingsOk,triggerDirectChoice,inlineGroupOk,branchSettingsOpen});process.exitCode=1 }

const concurrencySelect = document.querySelector('.rule-concurrency-field select')
const concurrencyDefaultOk = concurrencySelect?.value === 'single'
concurrencySelect.value = 'parallel'
concurrencySelect.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(30)
;[...document.querySelectorAll('.rule-editor-actions button')].find(button => button.textContent.includes('保存规则'))?.click()
await pause(80)
const savedGraph = savedRulesPayload?.find(rule => rule.rule_id === 'r_mount001')?.workflow
const savedEventGroup = savedGraph?.nodes.filter(action => action.type === 'event_group').at(-1)
const ifSavedOk = savedEventGroup?.group_type === 'if' && savedEventGroup.branches.length === 3 && savedEventGroup.branches.at(-1).else
  && !Object.hasOwn(savedEventGroup, 'condition_graph') && !Object.hasOwn(savedEventGroup, 'activation')
  && !savedGraph.edges.some(edge => edge.source === savedEventGroup.binding_id || edge.target === savedEventGroup.binding_id)
  && !Object.hasOwn(savedRulesPayload.find(rule => rule.rule_id === 'r_mount001'), 'actions')
console.log((ifSavedOk?'PASS':'FAIL')+' - saving permits unused free blocks and keeps explicit flat graph connections')
if (!ifSavedOk) process.exitCode = 1
const concurrencySavedOk = concurrencyDefaultOk
  && savedRulesPayload.find(rule => rule.rule_id === 'r_mount001')?.concurrency?.mode === 'parallel'
console.log((concurrencySavedOk?'PASS':'FAIL')+' - repeated triggers default to single and explicitly save parallel execution')
if (!concurrencySavedOk) process.exitCode = 1

await pause(350)
const connectedLine = document.querySelector('.node-link-hit[aria-label="控制连线操作"]')
const controlLineCount = document.querySelectorAll('.node-link-hit[aria-label="控制连线操作"]').length
connectedLine?.dispatchEvent(new window.MouseEvent('click', { bubbles:true, clientX:200, clientY:200 }))
await pause(30)
const disconnectButton = [...document.querySelectorAll('.canvas-context-menu button')].find(button => button.textContent.includes('断开连线'))
const disconnectMenu = document.querySelector('.canvas-context-menu')?.textContent
disconnectButton?.click()
await pause(350)
const disconnectedLineCount = document.querySelectorAll('.node-link-hit[aria-label="控制连线操作"]').length
const disconnectOk = !!disconnectButton && disconnectedLineCount === controlLineCount - 1
document.querySelector('button[title="撤销（Ctrl+Z）"]')?.click()
await pause(350)
const restoredConnection = document.querySelectorAll('.node-link-hit[aria-label="控制连线操作"]').length === controlLineCount
console.log((disconnectOk && restoredConnection?'PASS':'FAIL')+' - control connections can be disconnected from their menu and restored with undo')
if (!disconnectOk || !restoredConnection) process.exitCode = 1
if (!disconnectOk || !restoredConnection) console.error({ disconnectMenu, controlLineCount, disconnectedLineCount, restoredLineCount: document.querySelectorAll('.node-link-hit[aria-label="控制连线操作"]').length })
await pause(30)

const definitionsPanel = document.querySelector('.variables-editor')
definitionsPanel.open = true
let invalidTypeKeptDraft = true
for (const [buttonText, name] of [['添加常量', '批次号'], ['添加变量', '当前批次']]) {
  ;[...definitionsPanel.querySelectorAll('button')].find(button => button.textContent.includes(buttonText)).click()
  await pause(20)
  const definition = [...definitionsPanel.querySelectorAll('.variable-definition')].at(-1)
  const nameField = definition.querySelector('.variable-heading input')
  nameField.value = name
  nameField.dispatchEvent(new window.Event('input', { bubbles:true }))
  const typeField = definition.querySelector('select[aria-label="数据类型"]')
  const schemaField = definition.querySelector('textarea[aria-label="类型结构 JSON"]')
  for (const invalidSchema of ['{"type":123}', '{"type":{}}', '{"type":"int","max":1e400}']) {
    schemaField.value = invalidSchema
    schemaField.dispatchEvent(new window.Event('input', { bubbles:true }))
    await pause(20)
    invalidTypeKeptDraft &&= typeField.value === 'text' && !!definition.querySelector('.type-picker .danger-text')
  }
  typeField.value = 'int'
  typeField.dispatchEvent(new window.Event('change', { bubbles:true }))
  await pause(20)
  if (buttonText === '添加常量') {
    schemaField.value = '{"type":"int","min":9007199254740993,"max":9007199254740993,"enum":[9007199254740993]}'
    schemaField.dispatchEvent(new window.Event('input', { bubbles:true }))
    await pause(20)
  }
  const valueField = definition.querySelector('.typed-value-input input')
  valueField.value = buttonText === '添加常量' ? '9007199254740993' : '0'
  valueField.dispatchEvent(new window.Event('input', { bubbles:true }))
}
;[...definitionsPanel.querySelectorAll('button')].find(button => button.textContent.includes('添加常量')).click()
await pause(20)
const objectDefinition = [...definitionsPanel.querySelector('section').querySelectorAll('.variable-definition')].at(-1)
const objectNameField = objectDefinition.querySelector('.variable-heading input')
objectNameField.value = '业务对象'
objectNameField.dispatchEvent(new window.Event('input', { bubbles:true }))
const objectTypeField = objectDefinition.querySelector('select[aria-label="数据类型"]')
objectTypeField.value = 'any'
objectTypeField.dispatchEvent(new window.Event('change', { bubbles:true }))
const advancedEditor = objectDefinition.querySelector('.param-advanced')
const advancedHelp = advancedEditor?.querySelector('.inspector-lead')?.textContent || ''
const advancedCollapsed = !!advancedEditor && !advancedEditor.open
  && advancedEditor.querySelector('summary')?.textContent.trim() === '高级'
  && !advancedEditor.querySelector('details')
  && !objectDefinition.querySelector('textarea[aria-label="参数表达式 JSON"]')
  && ['$ref', '$convert', '$template'].every(token => advancedHelp.includes(token))
advancedEditor.open = true
await pause(20)
const objectExpression = objectDefinition.querySelector('textarea[aria-label="参数表达式 JSON"]')
const businessObject = { $literal:'business label', content:'保留字段' }
objectExpression.value = JSON.stringify(businessObject)
objectExpression.dispatchEvent(new window.Event('input', { bubbles:true }))
await pause(20)
const expressionTextPreserved = objectExpression.value === JSON.stringify(businessObject)
const objectValueField = objectDefinition.querySelector('.typed-value-input textarea')
const mixedObjectDisplayed = JSON.parse(objectValueField.value).content === '保留字段'
const savesBeforeInvalidJson = saveConfigCalls.length
let invalidJsonBlocksSave = true
for (const invalidText of ['{"limit":1e400}', '{"limit":000009007199254740993}']) {
  objectValueField.value = invalidText
  objectValueField.dispatchEvent(new window.Event('input', { bubbles:true }))
  await pause(20)
  invalidJsonBlocksSave &&= !objectValueField.checkValidity() && !!objectDefinition.querySelector('.typed-value-input .danger-text')
  definitionsPanel.querySelector('.variables-popover-head button').click()
  ;[...document.querySelectorAll('.rule-editor-actions button')].find(button => button.textContent.includes('保存规则')).click()
  await pause(20)
  invalidJsonBlocksSave &&= definitionsPanel.open && saveConfigCalls.length === savesBeforeInvalidJson
}
objectValueField.value = JSON.stringify({ ...businessObject, content:'已编辑字段' })
objectValueField.dispatchEvent(new window.Event('input', { bubbles:true }))
await pause(20)
const typedTextPreserved = objectValueField.value === JSON.stringify({ ...businessObject, content:'已编辑字段' })
;[...definitionsPanel.querySelectorAll('button')].find(button => button.textContent.includes('添加常量')).click()
await pause(20)
const fieldDefinition = [...definitionsPanel.querySelector('section').querySelectorAll('.variable-definition')].at(-1)
const fieldName = fieldDefinition.querySelector('.variable-heading input')
fieldName.value = '可选字段'
fieldName.dispatchEvent(new window.Event('input', { bubbles:true }))
const fieldSchema = fieldDefinition.querySelector('textarea[aria-label="类型结构 JSON"]')
fieldSchema.value = JSON.stringify({ type:'object', properties:{ count:'int', flag:'bool', label:'text', items:{ type:'array', items:'text' } } })
fieldSchema.dispatchEvent(new window.Event('input', { bubbles:true }))
await pause(20)
const fieldValue = fieldDefinition.querySelector('.typed-value-input textarea')
fieldValue.value = '{}'
fieldValue.dispatchEvent(new window.Event('input', { bubbles:true }))
await canvasOperation([...document.querySelectorAll('.graph-node-action')].at(-1), '变量赋值')
await pause(30)
const assignmentEditor = document.querySelector('.node-inspector-body')
const assignmentTarget = assignmentEditor.querySelector('select[aria-label="赋值目标变量"]')
assignmentTarget.value = [...assignmentTarget.options].find(option => option.value).value
assignmentTarget.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(20)
assignmentEditor.querySelector('.field-binding-button')?.click()
await pause(20)
const sourcePicker = assignmentEditor.querySelector('.binding-picker > select')
const constantOption = [...sourcePicker.options].find(option => option.textContent.includes('批次号'))
sourcePicker.value = constantOption.value
sourcePicker.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(20)
assignmentEditor.querySelector('.binding-picker-actions button').click()
await pause(20)
;[...assignmentEditor.querySelectorAll('.binding-value button')].find(button => button.textContent === '更换').click()
await pause(20)
const fieldPicker = assignmentEditor.querySelector('.binding-picker')
const fieldSources = fieldPicker.querySelector('select')
fieldSources.value = [...fieldSources.options].find(option => option.textContent.includes('业务对象')).value
fieldSources.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(20)
let invalidPathsBlockBinding = true
for (const path of invalidPaths) {
  const pathInput = fieldPicker.querySelector('input[aria-label="数据路径"]')
  pathInput.value = JSON.stringify(path)
  pathInput.dispatchEvent(new window.Event('input', { bubbles:true }))
  await pause(20)
  invalidPathsBlockBinding &&= fieldPicker.querySelector('.binding-picker-actions button').disabled && !!fieldPicker.querySelector('.danger-text')
}
fieldSources.value = [...fieldSources.options].find(option => option.textContent.includes('可选字段') && JSON.parse(option.value).$ref.path.length === 0).value
fieldSources.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(20)
const missingPolicy = [...fieldPicker.querySelectorAll('select')].find(select => [...select.options].some(option => option.value === 'default'))
missingPolicy.value = 'default'
missingPolicy.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(20)
const dataPath = fieldPicker.querySelector('input[aria-label="数据路径"]')
let fieldDefaultsOk = true
for (const [key, expected] of [['count','0'], ['flag','false'], ['label',''], ['items','[]'], ['count','0']]) {
  dataPath.value = JSON.stringify([key])
  dataPath.dispatchEvent(new window.Event('input', { bubbles:true }))
  await pause(20)
  fieldDefaultsOk &&= fieldPicker.querySelector('[aria-label="缺失时的默认值"]').value === expected
}
fieldPicker.querySelector('.binding-picker-actions button').click()
await pause(20)
;[...document.querySelectorAll('.rule-editor-actions button')].find(button => button.textContent.includes('保存规则')).click()
await pause(60)
const typedRule = savedRulesPayload?.find(rule => rule.rule_id === 'r_mount001')
const typedAssignment = ruleActions(typedRule).find(action => action.type === 'set_variable')
const variableEditorOk = typedRule?.constants?.[0]?.value?.$nmf_value?.data === '9007199254740993'
  && ['min', 'max'].every(bound => typedRule?.constants?.[0]?.value_type?.[bound]?.$nmf_value?.data === '9007199254740993')
  && typedRule?.constants?.[0]?.value_type?.enum?.[0]?.$nmf_value?.data === '9007199254740993'
  && typedRule?.variables?.[0]?.value_type === 'int'
  && typedAssignment?.variable === typedRule.variables[0].id
  && typedAssignment?.value?.$ref?.node === typedRule.constants.find(item => item.name === '可选字段')?.id
  && typedAssignment?.value?.$ref?.path?.join('|') === 'count'
  && typedAssignment?.value?.$ref?.on_missing === 'default'
  && typedAssignment?.value?.$ref?.default?.$literal === 0 && fieldDefaultsOk && invalidPathsBlockBinding
  && invalidTypeKeptDraft && mixedObjectDisplayed
  && advancedCollapsed && expressionTextPreserved && typedTextPreserved && invalidJsonBlocksSave
  && typedRule.constants.find(item => item.name === '业务对象')?.value?.content === '已编辑字段'
  && typedRule.constants.find(item => item.name === '业务对象')?.value?.$literal === 'business label'
console.log((variableEditorOk?'PASS':'FAIL')+' - variable editor saves precise constants and a bound assignment')
if (!variableEditorOk) { console.error({ assignmentTarget: typedAssignment?.variable, actualVariables: typedRule?.variables?.map(value => value.id), fieldDefaultsOk, invalidPathsBlockBinding, invalidTypeKeptDraft, mixedObjectDisplayed, advancedCollapsed, expressionTextPreserved, typedTextPreserved, invalidJsonBlocksSave, validation:document.querySelector('.rule-validation')?.textContent, saves:saveConfigCalls.length }); process.exitCode = 1 }

;[...document.querySelectorAll('.graph-node-action')].find(node => node.textContent.includes('宏录制动作'))?.click()
await pause(30)
const reopenMacroButton = [...document.querySelectorAll('.plugin-data-field button')].find(
  button => button.textContent.includes('1 个操作宏 · 1 步'),
)
reopenMacroButton?.click()
await new Promise(r => setTimeout(r, 50))
const reopenedMacroFrame = document.querySelector('.extension-page-frame')
const initMessages = []
if (reopenedMacroFrame?.contentWindow) {
  reopenedMacroFrame.contentWindow.postMessage = message => initMessages.push(message)
  window.dispatchEvent(new window.MessageEvent('message', {
    source: reopenedMacroFrame.contentWindow,
    data: { source:'notmyfault:extension-view', type:'ready' },
  }))
}
await new Promise(r => setTimeout(r, 20))
const reopenCall = [...bridgeCalls].reverse().find(call => (
  call.path === '/api/plugins/macro_run/extensions/commands/open_macro/invoke'
))
const macroReopensWithSavedSteps = reopenCall?.data?.current_value?.data?.steps?.length === 1
  && initMessages.every(message => message.type !== 'init' || message.state?.steps?.length === 1)
  && initMessages.filter(message => message.type === 'init').length <= 1
console.log((macroReopensWithSavedSteps?'PASS':'FAIL')+' - saved private macro reopens with its recorded steps')
if (!macroReopensWithSavedSteps) process.exitCode = 1
if (reopenedMacroFrame?.contentWindow) {
  window.dispatchEvent(new window.MessageEvent('message', {
    source: reopenedMacroFrame.contentWindow,
    data: {
      source:'notmyfault:extension-view', type:'invoke', request_id:'commit-2',
      command:'commit_macro', payload:{ steps:[
        { selector:{ display:{ control:'打开' } }, operation:'invoke' },
        { selector:{ display:{ control:'保存' } }, operation:'invoke' },
      ] },
    },
  }))
}
await new Promise(r => setTimeout(r, 50))
const saveAfterMacroReplacement = [...document.querySelectorAll('.rule-editor-actions button')].find(
  button => button.textContent.includes('保存规则'),
)
const replacedMacroMarksDraftDirty = document.querySelector('.plugin-data-field')?.textContent.includes('1 个操作宏 · 2 步')
  && saveAfterMacroReplacement?.disabled === false
console.log((replacedMacroMarksDraftDirty?'PASS':'FAIL')+' - replacing a saved macro marks the rule draft as changed')
if (!replacedMacroMarksDraftDirty) process.exitCode = 1

const testReplacedMacro = [...document.querySelectorAll('.rule-editor-actions button')].find(
  button => button.textContent.includes('测试规则'),
)
testReplacedMacro?.click()
await new Promise(r => setTimeout(r, 60))
const savedMacroSteps = ruleActions(savedRulesPayload?.find(rule => rule.rule_id === 'r_mount001')).find(action => action.type === 'macro_run')?.params?.macro?.data?.steps
const replacedMacroSavedBeforeTest = savedMacroSteps?.length === 2
console.log((replacedMacroSavedBeforeTest?'PASS':'FAIL')+' - testing a replaced macro persists the current draft first')
if (!replacedMacroSavedBeforeTest) process.exitCode = 1
;[...document.querySelectorAll('.test-prep-dialog button')].find(
  button => button.textContent.includes('用这些数据运行'),
)?.click()
await new Promise(r => setTimeout(r, 80))
const replacedMacroRunCall = [...bridgeCalls].reverse().find(call => call.path === '/api/rules/0/run')
const testedMacroSteps = ruleActions(replacedMacroRunCall?.data?.rule).find(action => action.type === 'macro_run')?.params?.macro?.data?.steps
const replacedMacroRunsCurrentDraft = testedMacroSteps?.length === 2
console.log((replacedMacroRunsCurrentDraft?'PASS':'FAIL')+' - testing a replaced macro executes the current steps')
if (!replacedMacroRunsCurrentDraft) process.exitCode = 1
;[...document.querySelectorAll('.test-result-dialog button')].find(
  button => button.textContent.includes('查看日志'),
)?.click()
await waitFor(() => document.querySelector('.run-center-page') && !document.querySelector('.rule-back-btn') && !document.querySelector('.test-result-dialog'), 3000)
const testLogsOpened = !!document.querySelector('.run-center-page')
  && !document.querySelector('.rule-back-btn')
  && !document.querySelector('.test-result-dialog')
console.log((testLogsOpened?'PASS':'FAIL')+' - test results open the run center from the rule editor')
if (!testLogsOpened) process.exitCode = 1

homeNav?.click()
await waitFor('.home-run-row')
const homeReloadedRuns = document.querySelector('.home-run-row')?.textContent.includes('挂载测试规则')
console.log((homeReloadedRuns?'PASS':'FAIL')+' - returning home loads recent runs without waiting for polling')
if (!homeReloadedRuns) process.exitCode = 1
const homeRunStatusesOk = [...document.querySelectorAll('.home-run-status')].map(label => label.textContent).join('|') === '失败|排队中|已超时|已丢弃|未知状态'
console.log((homeRunStatusesOk ? 'PASS' : 'FAIL') + ' - 首页显示排队、超时、丢弃和未知状态')
if (!homeRunStatusesOk) process.exitCode = 1

// 创建入口和用途示例只在自动化页出现，缺少插件时定向到插件页。
await openRuleLibrary()
;[...document.querySelectorAll('button')].find(
  button => button.textContent.includes('创建自动化'),
)?.click()
await new Promise(r => setTimeout(r, 50))
const unavailableTemplate = [...document.querySelectorAll('.automation-template')].find(
  button => button.textContent.includes('U盘插入后备份文件'),
)
const unavailableTemplateShown = unavailableTemplate?.textContent.includes('缺少')
unavailableTemplate?.click()
await new Promise(r => setTimeout(r, 100))
const unavailableTemplateRouted = document.querySelector('.plugin-search input')?.value === 'usb_insert'
  && document.querySelector('.plugin-missing-callout')?.textContent.includes('未找到插件 usb_insert')
console.log((unavailableTemplateShown && unavailableTemplateRouted?'PASS':'FAIL')+' - unavailable templates route to the required plugin')
if (!unavailableTemplateShown || !unavailableTemplateRouted) process.exitCode = 1

mockEngineState = 'running'
mockEngineRunning = true
simulateSlowStop = true
const targetedPluginSearch = document.querySelector('.plugin-search input')
targetedPluginSearch.value = ''
targetedPluginSearch.dispatchEvent(new window.Event('input', { bubbles:true }))
;[...document.querySelectorAll('.plugin-origin-switch button')].find(
  button => button.textContent.includes('内置'),
)?.click()
await new Promise(r => setTimeout(r, 40))
document.querySelector('.plugin-list-row .switch input')?.dispatchEvent(new window.Event('change', { bubbles: true }))
await new Promise(r => setTimeout(r, 50))
const restartConfirm = [...document.querySelectorAll('.app-dialog button')].find(
  button => button.textContent.includes('立即重启'),
)
restartConfirm?.click()
await new Promise(r => setTimeout(r, 1800))
const slowRestartOk = launchCalls === 1 && mockEngineState === 'running'
console.log((slowRestartOk?'PASS':'FAIL')+' - plugin restart waits until stopping reaches stopped')
if (!slowRestartOk) process.exitCode = 1

// 插件页要把"目录扫描结果"和"本次引擎会话的加载错误"分开显示。
mockPluginListRuntime = {
  engine_state:'running', diagnostics_available:true, plugin_error_count:1,
  plugin_errors:[{ store:'Action', plugin_id:'ghost_plugin', reason:'插件签名无效，拒绝加载' }],
}
mockPluginListExtraActions = {
  broken_json: { id:'broken_json', name:'坏掉的插件', origin:'user', enabled:true, params:[], outputs:[],
    _error:'JSON 解析失败: Expecting value', _unidentified:true },
  blocked_plugin: { id:'blocked_plugin', name:'检查不过的插件', origin:'builtin', enabled:true, params:[], outputs:[],
    checks:{ load_policy:{ mode:'permissive', allowed:false, errors:['签名校验失败'] } } },
  linux_only_builtin: { id:'linux_only_builtin', name:'仅 Linux 的内置插件', origin:'builtin', enabled:true, params:[], outputs:[],
    platform_compatible:false, availability:'unavailable', unavailable_reasons:['当前平台不支持'] },
  linux_only_user: { id:'linux_only_user', name:'用户装的仅 Linux 插件', origin:'user', enabled:true, params:[], outputs:[],
    platform_compatible:false, availability:'unavailable', unavailable_reasons:['当前平台不支持'],
    checks:{ load_policy:{ mode:'permissive', allowed:false, errors:['当前平台入口不存在'] } } },
}
;[...document.querySelectorAll('.plugin-session-errors button')].find(
  button => button.textContent.includes('刷新'),
)?.click()
await waitFor('.plugin-session-errors code')
const pluginTypeFilter = document.querySelector('select.plugin-type-filter')
if (pluginTypeFilter) {
  pluginTypeFilter.value = 'all'
  pluginTypeFilter.dispatchEvent(new window.Event('change', { bubbles:true }))
}
await new Promise(r => setTimeout(r, 60))
const pluginSearch = document.querySelector('.plugin-search input')
const selectedBeforeSearch = !!document.querySelector('.plugin-detail-view')
pluginSearch.value = 'no-matching-plugin-in-fixtures'
pluginSearch.dispatchEvent(new window.Event('input', { bubbles:true }))
await waitFor('.plugin-list-empty')
const emptySearchClearsDetail = selectedBeforeSearch && !document.querySelector('.plugin-detail-view')
pluginSearch.value = ''
pluginSearch.dispatchEvent(new window.Event('input', { bubbles:true }))
await waitFor('.plugin-detail-view')
console.log((emptySearchClearsDetail && document.querySelector('.plugin-detail-view') ? 'PASS' : 'FAIL') + ' - plugin details follow the filter results')
if (!emptySearchClearsDetail || !document.querySelector('.plugin-detail-view')) process.exitCode = 1
const sessionErrorArea = document.querySelector('.plugin-session-errors')
const sessionErrorShown = sessionErrorArea?.textContent.includes('ghost_plugin')
  && sessionErrorArea?.textContent.includes('插件签名无效，拒绝加载')
  && !document.querySelector('.plugin-list-row b')?.textContent.includes('ghost_plugin')
const blockedRow = [...document.querySelectorAll('.plugin-list-row')].find(
  row => row.textContent.includes('检查不过的插件'),
)
const blockedRowOk = blockedRow?.querySelector('.plugin-list-status')?.textContent.trim() === '检查未通过'
const hiddenBuiltinOk = ![...document.querySelectorAll('.plugin-list-row')]
  .some(row => row.textContent.includes('仅 Linux 的内置插件'))
;[...document.querySelectorAll('.plugin-origin-switch button')].find(
  button => button.textContent.includes('用户'),
)?.click()
await new Promise(r => setTimeout(r, 60))
const brokenRow = [...document.querySelectorAll('.plugin-list-row')].find(
  row => row.textContent.includes('坏掉的插件'),
)
const brokenRowOk = brokenRow?.querySelector('.plugin-list-status')?.textContent.trim() === '无法读取'
  && !brokenRow?.querySelector('.switch input')
const userUnavailableRow = [...document.querySelectorAll('.plugin-list-row')].find(
  row => row.textContent.includes('用户装的仅 Linux 插件'),
)
const userUnavailableOk = userUnavailableRow?.querySelector('.plugin-list-status')?.textContent.trim() === '当前不可用'
console.log((sessionErrorShown && brokenRowOk && blockedRowOk && hiddenBuiltinOk && userUnavailableOk?'PASS':'FAIL')+' - plugin page separates session load errors from the directory list')
if (!sessionErrorShown || !brokenRowOk || !blockedRowOk || !hiddenBuiltinOk || !userUnavailableOk) process.exitCode = 1

mockPluginListRuntime = {
  engine_state:'stopped', diagnostics_available:true, plugin_error_count:1,
  plugin_errors:[{ store:'Action', plugin_id:'ghost_plugin', reason:'插件签名无效，拒绝加载' }],
}
;[...document.querySelectorAll('.plugin-session-errors button')].find(
  button => button.textContent.includes('刷新'),
)?.click()
await waitFor(() => document.querySelector('.plugin-session-errors')?.textContent.includes('加载结果未确认'))
const unconfirmedShown = document.querySelector('.plugin-session-errors')?.textContent.includes('加载结果未确认')
  && document.querySelector('.plugin-session-errors')?.textContent.includes('上一次引擎会话')
  && !document.querySelector('.plugin-session-errors')?.textContent.includes('本次引擎会话有')
console.log((unconfirmedShown?'PASS':'FAIL')+' - stopped engine shows the load result as unconfirmed')
if (!unconfirmedShown) process.exitCode = 1

// 整个列表请求失败时要说明当前显示的是上次结果，并保留重试
mockPluginListFail = true
;[...document.querySelectorAll('.plugin-session-errors button')].find(
  button => button.textContent.includes('刷新'),
)?.click()
await waitFor(() => document.querySelector('.plugin-session-errors')?.textContent.includes('插件列表刷新失败'))
const listFailureShown = document.querySelector('.plugin-session-errors')?.textContent.includes('插件列表刷新失败')
  && Boolean([...document.querySelectorAll('.plugin-session-errors button')].find(button => button.textContent.includes('重试')))
console.log((listFailureShown?'PASS':'FAIL')+' - plugin list refresh failure keeps the last result and offers retry')
if (!listFailureShown) process.exitCode = 1
mockPluginListFail = false
;[...document.querySelectorAll('.plugin-session-errors button')].find(
  button => button.textContent.includes('重试'),
)?.click()
await new Promise(r => setTimeout(r, 80))
const listRetryCleared = !document.querySelector('.plugin-session-errors')?.textContent.includes('插件列表刷新失败')
console.log((listRetryCleared?'PASS':'FAIL')+' - retrying the plugin list clears the failure notice')
if (!listRetryCleared) process.exitCode = 1
mockPluginListRuntime = null
mockPluginListExtraActions = null

await openRuleLibrary()
document.querySelector('.rule-library-row-main')?.click()
await waitFor('.rule-title-capsule')
document.querySelector('button[aria-label="打开 AI 起草"]')?.click()
await waitFor('.ai-editor-panel')
mockAiDraftResultType = 'existing_rule_draft'
await sendNaturalDraft('更新当前自动化的提醒内容')
const applyExistingDraft = await waitFor(() => [...document.querySelectorAll('.ai-rule-card button')]
  .find(button => button.textContent.includes('全部应用')))
applyExistingDraft?.click()
await waitFor(() => document.querySelector('.rule-title-capsule')?.textContent.includes('AI 更新已有规则'))
const existingDraftAppliedInEditor = [...document.querySelectorAll('.rule-editor-actions button')]
  .find(button => button.textContent.includes('保存规则'))?.disabled === false
document.querySelector('.rule-history-actions button[aria-label="撤销"]')?.click()
await waitFor(() => document.querySelector('.rule-title-capsule')?.textContent.includes('挂载测试规则'))
const existingDraftUndoRestoresSavedBaseline = [...document.querySelectorAll('.rule-editor-actions button')]
  .find(button => button.textContent.includes('保存规则'))?.disabled === true
console.log((existingDraftAppliedInEditor && existingDraftUndoRestoresSavedBaseline?'PASS':'FAIL')+' - applying an AI draft to an existing rule preserves identity and undo history')
if (!existingDraftAppliedInEditor || !existingDraftUndoRestoresSavedBaseline) process.exitCode = 1
document.querySelector('.rule-back-btn')?.click()
await waitFor('.rules-library')
mockAiDraftResultType = 'rule_draft'

// 删除最后一条自动化后，首页只显示一次去往自动化页的首次引导。
await openRuleLibrary()
document.querySelector('.rule-library-row .icon-btn-danger')?.click()
await new Promise(r => setTimeout(r, 30))
;[...document.querySelectorAll('.app-dialog button')].find(button => button.textContent.trim() === '删除')?.click()
await new Promise(r => setTimeout(r, 80))
const emptyAutomationPageOk = !!document.querySelector('.automation-create-panel')
  && !document.querySelector('.rule-library-row')
homeNav?.click()
await new Promise(r => setTimeout(r, 60))
const firstRunHomeOk = document.querySelector('.dashboard-first-run')?.textContent.includes('创建第一条自动化')
  && !document.querySelector('.dashboard-home .automation-template')
document.querySelector('.dashboard-first-run button')?.click()
await new Promise(r => setTimeout(r, 60))
const firstRunRoutedOk = !!document.querySelector('.automation-create-panel')
  && document.querySelector('.rules-library')?.textContent.includes('创建、测试和管理这台电脑上的自动化')
console.log((emptyAutomationPageOk && firstRunHomeOk && firstRunRoutedOk?'PASS':'FAIL')+' - empty home points once to the automation page')
if (!emptyAutomationPageOk || !firstRunHomeOk || !firstRunRoutedOk) process.exitCode = 1

const pluginsNav = [...document.querySelectorAll('.nav-item')].find(
  item => item.textContent.includes('插件'),
)
pluginsNav?.click()
await waitFor('.plugin-management-page')
if ([...document.querySelectorAll('.page-head button')].some(button => button.textContent.trim() === '插件索引')) {
  throw new Error('插件索引入口仍然存在')
}
;[...document.querySelectorAll('.page-head button')].find(
  button => button.textContent.includes('安装插件'),
)?.click()
await pause(20)
const installDialogBackdrop = document.querySelector('.nmf-dialog-backdrop')
const installDropzone = document.querySelector('.preview-step .dropzone')
installDialogBackdrop?.focus()
const shiftTabFromBackdrop = new window.KeyboardEvent('keydown', { key:'Tab', shiftKey:true, bubbles:true, cancelable:true })
installDialogBackdrop?.dispatchEvent(shiftTabFromBackdrop)
const dialogFocusWrapsBackward = shiftTabFromBackdrop.defaultPrevented
  && document.activeElement === installDialogBackdrop?.querySelector('.preview-step button:last-of-type')
const pluginUploadIsKeyboardButton = installDropzone?.tagName === 'BUTTON' && installDropzone.type === 'button'
console.log((dialogFocusWrapsBackward && pluginUploadIsKeyboardButton?'PASS':'FAIL')+' - plugin upload dialog traps reverse focus and exposes a keyboard upload button')
if (!dialogFocusWrapsBackward || !pluginUploadIsKeyboardButton) process.exitCode = 1
const packageInput = document.querySelector('input[type="file"][accept=".nmfp"]')
Object.defineProperty(packageInput, 'files', {
  configurable:true,
  value:[new window.File(['package'], 'author-signed.nmfp')],
})
packageInput.dispatchEvent(new window.Event('change', { bubbles:true }))
await pause(80)
failNextPluginInstall = true
document.querySelector('.preview-foot-actions .btn-filled')?.click()
document.querySelector('.preview-foot-actions .btn-filled')?.click()
await pause(40)
const signingPasswordInput = document.querySelector('.install-dialog input[type="password"]')
signingPasswordInput.value = 'local-signing-password'
signingPasswordInput.dispatchEvent(new window.Event('input', { bubbles:true }))
;[...document.querySelectorAll('.install-dialog button')].find(
  button => button.textContent.trim() === '确认',
)?.click()
await pause(100)
const signingPasswordUsesDedicatedField = pluginInstallForms.length === 1
  && pluginInstallForms[0].preview_token === 'preview-author-signed'
  && pluginInstallForms[0].signing_password === 'local-signing-password'
  && !('password' in pluginInstallForms[0])
console.log((signingPasswordUsesDedicatedField?'PASS':'FAIL')+' - author counter-signing uses the signing_password form field')
if (!signingPasswordUsesDedicatedField) process.exitCode = 1
const retryForceCheckbox = document.querySelector('.preview-foot input[type="checkbox"]')
retryForceCheckbox?.click()
document.querySelector('.preview-foot-actions .btn-filled')?.click()
const retrySigningPasswordInput = await waitFor(() => document.querySelector('.install-dialog input[type="password"]'))
if (!retrySigningPasswordInput || retrySigningPasswordInput.value !== '') throw new Error('安装重试未重新请求私钥密码')
retrySigningPasswordInput.value = 'local-signing-password'
retrySigningPasswordInput.dispatchEvent(new window.Event('input', { bubbles:true }))
;[...document.querySelectorAll('.install-dialog button')].find(
  button => button.textContent.trim() === '确认',
)?.click()
await waitFor(() => document.querySelector('.app-dialog')?.textContent.includes('重启引擎使更改生效？') && !document.querySelector('.install-dialog'), 2000)
const pluginInstallRetryReuploadsFile = pluginInstallForms.length === 2
  && pluginInstallForms.every(form => form.file?.name === 'author-signed.nmfp')
  && pluginInstallForms[1]?.force === 'true'
  && !document.querySelector('.install-dialog')
console.log((pluginInstallRetryReuploadsFile?'PASS':'FAIL')+' - plugin install retry resends its package and prevents duplicate submission')
if (!pluginInstallRetryReuploadsFile) process.exitCode = 1
;[...document.querySelectorAll('.app-dialog button')].find(button => button.textContent.trim() === '取消')?.click()

settingsNav?.click()
await waitFor('.settings-root-list')
;[...document.querySelectorAll('.settings-root-list button')].find(button => button.textContent.includes('系统与诊断'))?.click()
await waitFor('.log-file-select')
await pause(20)
const unsupportedServiceHidden = !document.querySelector('.settings-platform-service')
mockPlatformService = { supported:true, active:false, can_install:true, detail:'需要管理员授权。' }
const diagnosticsButton = () => [...document.querySelectorAll('.settings-root-list button')].find(button => button.textContent.includes('系统与诊断'))
;[...document.querySelectorAll('.settings-root-list button')].find(button => button.textContent.includes('常规'))?.click()
await waitFor(() => !document.querySelector('.log-file-select'))
diagnosticsButton()?.click()
let respondToInstall
let serviceInstallCalls = 0
requestPlatformInstallation = () => {
  serviceInstallCalls++
  return new Promise(resolve => { respondToInstall = resolve })
}
const installServiceButton = await waitFor('.settings-platform-service button')
installServiceButton?.click()
await waitFor('.settings-platform-service button:disabled')
installServiceButton?.click()
respondToInstall({ ok:false, cancelled:true })
await waitFor(() => document.querySelector('.settings-platform-service [role="status"]')?.textContent === '已取消安装')
installServiceButton?.click()
await waitFor('.settings-platform-service button:disabled')
respondToInstall({ ok:false, error:'未取得管理员授权。' })
await waitFor(() => document.querySelector('.settings-platform-service [role="status"]')?.textContent === '未取得管理员授权。')
installServiceButton?.click()
await waitFor('.settings-platform-service button:disabled')
mockPlatformService = { supported:true, active:true, can_install:false, detail:'服务已启用。' }
respondToInstall({ ok:true })
await waitFor(() => document.querySelector('.settings-platform-service [role="status"]')?.textContent === '系统服务已启用')
const platformInstallOk = unsupportedServiceHidden && serviceInstallCalls === 3 && !document.querySelector('.settings-platform-service button')
console.log((platformInstallOk ? 'PASS' : 'FAIL') + ' - system service installation handles cancel, failure, retry and repeated clicks')
if (!platformInstallOk) process.exitCode = 1
delayHistoricalLogReads = true
const logFileSelect = document.querySelector('.log-file-select')
function selectHistoricalLog(name) {
  logFileSelect.value = name
  logFileSelect.dispatchEvent(new window.Event('change', { bubbles:true }))
}
selectHistoricalLog('A.log')
await waitFor(() => pendingHistoricalLogReads.some(request => request.name === 'A.log'))
selectHistoricalLog('B.log')
await waitFor(() => pendingHistoricalLogReads.some(request => request.name === 'B.log'))
selectHistoricalLog('A.log')
await pause(20)
pendingHistoricalLogReads.find(request => request.name === 'B.log')?.resolve([
  { ts:'00:00:02', level:'INFO', text:'日志 B' },
])
pendingHistoricalLogReads.find(request => request.name === 'A.log')?.resolve([
  { ts:'00:00:01', level:'INFO', text:'日志 A' },
])
const latestSelectionWinsLogRace = await waitFor(() => document.querySelector('.log-text')?.textContent === '日志 A')
delayHistoricalLogReads = false
console.log((latestSelectionWinsLogRace?'PASS':'FAIL')+' - returning to an in-flight log file displays its latest response')
if (!latestSelectionWinsLogRace) process.exitCode = 1

const sseDeclaresEventStream = engineRequestHeaders?.Accept === 'text/event-stream'
console.log((sseDeclaresEventStream?'PASS':'FAIL')+' - SSE 请求声明 text/event-stream，避开 30 秒通用超时')
if (!sseDeclaresEventStream) process.exitCode = 1

rulesNav?.click()
await waitFor('.rules-library')
;[...document.querySelectorAll('.rules-library button')].find(button => button.textContent.includes('创建自动化'))?.click()
await waitFor('.automation-create-panel')
openBlankRule()?.click()
if (!await waitFor('.rule-title-capsule')) throw new Error('空白规则按钮没有打开编辑器')
const aiPanelToggle = () => [...document.querySelectorAll('.rule-editor-actions button')].find(
  button => (button.title || '').includes('AI 起草'),
)
let aiPanelStaysMounted = true
if (aiPanelToggle()) {
  aiPanelToggle()?.click()
  await pause(50)
  aiPanelToggle()?.click()
  await pause(50)
  aiPanelStaysMounted = !!document.querySelector('.ai-editor-panel')
}
console.log((aiPanelStaysMounted ? 'PASS' : 'FAIL') + ' - collapsing the AI panel keeps its conversation mounted')
if (!aiPanelStaysMounted) process.exitCode = 1
document.querySelector('.rule-title-edit')?.click()
const blankRuleNameInput = await waitFor('.rule-title-capsule input')
if (!blankRuleNameInput) throw new Error('规则名称输入框没有打开')
blankRuleNameInput.value = '临时新规则'
blankRuleNameInput.dispatchEvent(new window.Event('input', { bubbles: true }))
await pause(400)
const newRuleRecovery = JSON.parse(window.localStorage.getItem('notmyfault.ruleDraft.v1') || 'null')
const newRuleRecoveryOk = newRuleRecovery?.isNew === true
  && newRuleRecovery?.draft?.name === '临时新规则'
console.log((newRuleRecoveryOk ? 'PASS' : 'FAIL') + ' - unsaved new rule drafts are persisted for recovery')
if (!newRuleRecoveryOk) process.exitCode = 1
document.querySelector('.rule-back-btn')?.click()
const leaveNewRule = await waitFor(() => document.querySelector('.app-dialog'))
;[...leaveNewRule.querySelectorAll('button')].find(button => button.textContent.trim() === '放弃')?.click()
await waitFor(() => !document.querySelector('.rule-editor-page'))

const connectionsBeforeUnmount = engineConnections
document.getElementById('app').__vue_app__.unmount()
await pause(1100)
if (engineConnections !== connectionsBeforeUnmount) throw new Error('Dashboard 关闭后仍在重连 SSE')
window.close()
console.log('\nDashboard mount test: ' + (process.exitCode ? 'FAIL' : 'PASS'))
