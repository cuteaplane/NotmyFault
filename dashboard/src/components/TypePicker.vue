<script setup>
import { computed, ref, watch } from 'vue'
import { store } from '../lib/store'
import { parseExactJson, typeLabels, typeSpec } from '../lib/valueTypes'
const props = defineProps({ modelValue: { type: [String, Object], default: 'text' } })
const emit = defineEmits(['update:modelValue'])
const spec = computed(() => typeSpec(props.modelValue))
const custom = computed(() => Object.entries(store.schema.data_types?.custom || {}).filter(([, type]) => type.binding === 'shared'))
const schemaText = ref(''), error = ref('')
const schemaControl = ref(null)
watch(error, value => schemaControl.value?.setCustomValidity(value))
watch(() => props.modelValue, value => { schemaText.value = JSON.stringify(typeSpec(value), null, 2); error.value = '' }, { immediate: true, deep: true })
const previousTypes = new Map()
function choose(type) {
  previousTypes.set(spec.value.type, JSON.parse(JSON.stringify(props.modelValue)))
  const presets = { timestamp: { type, unit: 'seconds' }, duration: { type, unit: 'seconds' }, array: { type, items: 'text' }, union: { type, variants: ['text', 'null'] } }
  emit('update:modelValue', previousTypes.get(type) || presets[type] || type)
}
function editSchema(text) {
  schemaText.value = text
  try { const value = parseExactJson(text); if (!value || typeof value !== 'object' || typeof value.type !== 'string' || !value.type) throw new Error(); emit('update:modelValue', value); error.value = '' }
  catch { error.value = '请输入包含 type 的 JSON 类型声明' }
}
function setOption(key, value) { emit('update:modelValue', { ...spec.value, [key]: value }) }
</script>
<template>
  <div class="type-picker">
    <div class="type-picker-row">
      <select :value="spec.type" class="select" aria-label="数据类型" @change="choose($event.target.value)">
        <option v-for="(label, id) in typeLabels" :key="id" :value="id">{{ label }}</option>
        <option v-for="([id, type]) in custom" :key="id" :value="id" :disabled="!type.available">{{ type.label }} · {{ id }}{{ type.available ? '' : '（不可用）' }}</option>
        <option v-if="!typeLabels[spec.type] && !custom.some(([id]) => id === spec.type)" :value="spec.type">{{ spec.type }}（未安装）</option>
      </select>
      <select v-if="['timestamp', 'duration'].includes(spec.type)" :value="spec.unit || 'seconds'" class="select type-unit-select" aria-label="时间单位" @change="setOption('unit', $event.target.value)"><option value="seconds">秒</option><option value="milliseconds">毫秒</option></select>
      <label class="type-nullable-check"><input type="checkbox" :checked="spec.nullable" @change="setOption('nullable', $event.target.checked)">允许空值</label>
    </div>
    <details class="type-schema-details"><summary>类型结构</summary><textarea ref="schemaControl" :value="schemaText" class="text-field textarea-field" rows="4" aria-label="类型结构 JSON" @input="editSchema($event.target.value)" /><p v-if="error" class="danger-text">{{ error }}</p></details>
  </div>
</template>
<style scoped>
.type-picker { display: grid; gap: 8px; }
.type-picker-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.type-picker-row > .select:first-child { flex: 1 1 180px; height: 40px; }
.type-unit-select { width: auto; min-width: 96px; height: 40px; }
.type-nullable-check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 40px;
  padding: 0 12px;
  border: 1px solid var(--md-outline-variant);
  border-radius: var(--r-sm);
  background: var(--md-surface-c-lowest);
  color: var(--md-on-surface);
  font: var(--ts-label-m);
  white-space: nowrap;
  cursor: pointer;
}
.type-schema-details > summary {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  font: var(--ts-label-s);
  color: var(--md-on-surface-variant);
  list-style: none;
}
.type-schema-details > summary::-webkit-details-marker { display: none; }
.type-schema-details > summary::before { content: '▸'; display: inline-block; width: 1em; }
.type-schema-details[open] > summary::before { content: '▾'; }
.type-schema-details .textarea-field { margin-top: 6px; font-family: var(--font-mono, ui-monospace, monospace); font-size: 12px; min-height: 92px; }
</style>
