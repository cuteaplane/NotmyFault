<script setup>
import { computed, ref } from 'vue'
import { store } from '../lib/store'
import { useWindowListener } from '../composables/useWindowListener'
import { createBindingId, variableBindingSources, expandBindingSources, collectReferences } from '../lib/bindings'
import { defaultTypedValue } from '../lib/valueTypes'
import TypePicker from './TypePicker.vue'
import ParamInput from './ParamInput.vue'
const props = defineProps({ rule: Object })
const detailsRef = ref(null)
const constants = computed(() => expandBindingSources(variableBindingSources(props.rule, { constantsOnly: true }), store.schema.data_types?.custom))
const totalCount = computed(() => (props.rule.constants?.length || 0) + (props.rule.variables?.length || 0))
function add(field) {
  const constant = field === 'constants'
  ;(props.rule[field] ||= []).push({ id: createBindingId(constant ? 'constant' : 'variable'), name: constant ? '新常量' : '新变量', value_type: 'text', [constant ? 'value' : 'initial']: '' })
}
const referenceCounts = computed(() => {
  const counts = new Map()
  for (const reference of collectReferences(props.rule)) counts.set(reference.node, (counts.get(reference.node) || 0) + 1)
  return counts
})
function references(id) { return referenceCounts.value.get(id) || 0 }
function closePanel() {
  if (detailsRef.value) detailsRef.value.open = false
}
useWindowListener('pointerdown', event => {
  if (!detailsRef.value?.open) return
  if (detailsRef.value.contains(event.target)) return
  if ([...detailsRef.value.querySelectorAll('input,textarea,select')].some(control => !control.checkValidity())) return
  detailsRef.value.open = false
})
</script>
<template>
  <details ref="detailsRef" class="variables-editor">
    <summary>
      <span class="material-symbols-outlined">data_object</span>
      <span>常量与变量</span>
      <span class="variables-count">{{ totalCount }}</span>
      <span class="material-symbols-outlined variables-caret" aria-hidden="true">expand_more</span>
    </summary>
    <div class="variables-editor-popover">
      <header class="variables-popover-head">
        <div>
          <strong>常量与变量</strong>
          <p class="inspector-lead">常量可用于触发配置和动作。变量在每次运行开始时独立初始化，可通过赋值动作更新。</p>
        </div>
        <button type="button" class="icon-btn" aria-label="收起常量与变量" title="收起" @click="closePanel">
          <span class="material-symbols-outlined">close</span>
        </button>
      </header>
      <div class="variables-sections">
        <section v-for="field in ['constants', 'variables']" :key="field" class="variables-section">
          <div class="variables-section-head">
            <h3>{{ field === 'constants' ? '规则常量' : '运行变量' }}</h3>
            <button type="button" class="btn btn-tonal btn-sm" @click="add(field)">
              <span class="material-symbols-outlined">add</span>{{ field === 'constants' ? '添加常量' : '添加变量' }}
            </button>
          </div>
          <p v-if="!(rule[field] || []).length" class="variables-empty">
            {{ field === 'constants' ? '还没有定义规则常量。' : '还没有定义运行变量。' }}
          </p>
          <article v-for="(item, index) in rule[field] || []" :key="item.id" class="variable-definition">
            <div class="variable-heading">
              <input v-model="item.name" class="text-field" aria-label="常量或变量名称" placeholder="输入名称">
              <small class="variable-ref-badge">{{ item.id }} · {{ references(item.id) }} 处引用</small>
              <button type="button" class="icon-btn danger-text" :title="references(item.id) ? `删除后有 ${references(item.id)} 处引用需要修改` : '删除定义'" @click="rule[field].splice(index, 1)">
                <span class="material-symbols-outlined">delete</span>
              </button>
            </div>
            <TypePicker v-model="item.value_type" />
            <div class="variable-flags">
              <label class="variable-flag"><input v-model="item.sensitive" type="checkbox">内容敏感，在运行记录中隐藏</label>
              <label v-if="field === 'variables'" class="variable-flag"><input type="checkbox" :checked="Object.hasOwn(item, 'initial')" @change="$event.target.checked ? item.initial = defaultTypedValue(item.value_type) : delete item.initial">设置初始值</label>
            </div>
            <ParamInput v-if="field === 'constants' || Object.hasOwn(item, 'initial')" :def="{ name: item.id, label: field === 'constants' ? '常量值' : '初始值', type: 'string', value_type: item.value_type }" v-model="item[field === 'constants' ? 'value' : 'initial']" allow-binding :binding-sources="constants.filter(source => source.value.$ref.node !== item.id)" />
          </article>
        </section>
      </div>
    </div>
  </details>
</template>
<style scoped>
.variables-editor { position: relative; }
.variables-editor > summary {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 36px;
  padding: 0 12px 0 10px;
  border: 1px solid var(--md-outline-variant);
  border-radius: var(--r-full);
  background: var(--md-surface-c-low);
  color: var(--md-on-surface);
  font: var(--ts-label-l);
  cursor: pointer;
  user-select: none;
  list-style: none;
  transition: background-color .16s ease, border-color .16s ease;
}
.variables-editor > summary::-webkit-details-marker { display: none; }
.variables-editor > summary:hover {
  background: var(--md-surface-c-high);
}
.variables-editor[open] > summary {
  border-color: var(--md-primary);
  background: var(--md-secondary-container);
  color: var(--md-on-secondary-container);
}
.variables-editor > summary > .material-symbols-outlined:first-child {
  font-size: 18px;
  color: var(--md-primary);
}
.variables-count {
  display: inline-grid;
  min-width: 20px;
  height: 20px;
  place-items: center;
  padding: 0 6px;
  border-radius: var(--r-full);
  background: color-mix(in srgb, currentColor 12%, transparent);
  font: var(--ts-label-s);
  font-variant-numeric: tabular-nums;
}
.variables-caret {
  font-size: 18px;
  color: var(--md-on-surface-variant);
  transition: transform .18s ease;
}
.variables-editor[open] .variables-caret {
  transform: rotate(180deg);
}
.variables-editor-popover {
  position: absolute;
  top: calc(100% + 8px);
  left: 0;
  z-index: 30;
  width: min(640px, calc(100vw - 48px));
  max-height: min(72vh, 580px);
  overflow-y: auto;
  padding: 16px 18px 18px;
  border: 1px solid var(--md-outline-variant);
  border-radius: var(--r-lg);
  background: var(--md-surface-c);
  box-shadow: var(--md-elev3);
}
.variables-popover-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--md-outline-variant);
}
.variables-popover-head strong {
  display: block;
  font: var(--ts-title-m);
  color: var(--md-on-surface);
}
.variables-popover-head .inspector-lead {
  margin: 4px 0 0;
  font: var(--ts-body-s);
}
.variables-popover-head .icon-btn { flex: none; }
.variables-sections {
  display: grid;
  gap: 16px;
  margin-top: 14px;
}
.variables-section {
  display: grid;
  gap: 10px;
}
.variables-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.variables-section h3 {
  margin: 0;
  font: var(--ts-label-l);
  color: var(--md-on-surface);
}
.variables-empty {
  margin: 0;
  padding: 12px 14px;
  border: 1px dashed var(--md-outline-variant);
  border-radius: var(--r-sm);
  background: var(--md-surface-c-low);
  color: var(--md-on-surface-variant);
  font: var(--ts-body-s);
}
.variable-definition {
  display: grid;
  gap: 10px;
  padding: 14px;
  border: 1px solid var(--md-outline-variant);
  border-radius: var(--r-md);
  background: var(--md-surface-c-low);
}
.variable-heading {
  display: flex;
  align-items: center;
  gap: 8px;
}
.variable-heading input {
  flex: 1;
  height: 40px;
}
.variable-ref-badge {
  flex: none;
  padding: 4px 8px;
  border-radius: var(--r-full);
  background: var(--md-surface-c-high);
  color: var(--md-on-surface-variant);
  font: var(--ts-label-s);
}
.variable-flags {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.variable-flag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--md-on-surface-variant);
  font: var(--ts-body-s);
  cursor: pointer;
}
</style>
