<!--
  告警抽屉 —— 从顶部「未确认告警」按钮打开的浮层。

  【为什么单独做一个抽屉，而不是复用右侧栏的「实时告警」面板】
  右侧栏只存在于「水面监视 / 水下监视」两个视图
  （综合态势页是 `is-fullpage` 模式，左右栏整体隐藏）。
  而值班人员看告警的习惯是在**综合态势**页也随时能看到待办 ——
  那才是「总览」该有的东西。

  所以做成抽屉：
  · 挂在 Header 上 → 所有视图都能打开
  · 覆盖在当前页面上 → 不破坏综合态势的大图布局

  【两个视图共用同一份告警状态】
  告警数据来自 `stream-client` 的模块级 reactive 单例
  （`alertList` / `alertStats`），不是组件内部状态。
  所以：
  · 右侧栏确认一条 → 这里立刻变成「已确认」
  · 这里确认一条 → 右侧栏的徽标立刻减一
  · 另一个浏览器确认 → WS 推 `alert_ack` → 两边都更新
  天然一致，不需要额外的同步逻辑。

  【第 N 轮放在详情里】
  列表只显示「级别 / 目标 / 触发时间」三要素 —— 值班时先看这三样。
  轮次号是**排查时**才需要的信息（这个目标已经反复出问题几轮了），
  放在展开的详情里，不占列表的视觉重心。
-->

<template>
  <div v-if="open" class="alert-drawer-backdrop" @click.self="close">
    <section class="alert-drawer" role="dialog" aria-label="实时告警">
      <header class="alert-drawer-head">
        <h2>实时告警</h2>
        <span class="alert-drawer-count">
          待确认 <b>{{ alertStats.unacked }}</b> / 共 {{ alertStats.total }}
        </span>
        <button class="alert-drawer-close" aria-label="关闭告警抽屉" @click="close">✕</button>
      </header>

      <!-- 筛选：待确认 / 全部 -->
      <div class="alert-drawer-tabs" role="group" aria-label="告警筛选">
        <button :class="{ 'is-on': filter === 'pending' }" @click="filter = 'pending'">
          待确认 <b>{{ alertStats.unacked }}</b>
        </button>
        <button :class="{ 'is-on': filter === 'all' }" @click="filter = 'all'">
          全部 <b>{{ alertStats.total }}</b>
        </button>
      </div>

      <div class="alert-drawer-list">
        <div v-if="!visible.length" class="empty-state">
          {{ filter === 'pending' ? '没有待确认的告警' : '暂无告警' }}
        </div>

        <article
          v-for="a in visible"
          :key="a.alert_id"
          class="alert-card"
          :class="[a.severity, { acked: a.acked }]"
        >
          <!-- 三要素：级别 / 目标 / 触发时间 -->
          <div class="alert-card-head">
            <span class="alert-sev">{{ severityLabel(a.severity) }}</span>
            <span class="alert-card-target">{{ a.target_id }}</span>
            <span class="alert-card-time">{{ formatTime(a.first_trigger_ms) }}</span>
            <span class="alert-state">{{ a.acked ? '已确认' : '待确认' }}</span>
          </div>

          <p class="alert-card-msg">{{ a.message }}</p>

          <div class="alert-card-actions">
            <button class="ws-button" :data-locate="a.target_id" @click="locate(a)">定位目标</button>
            <button class="ws-button" @click="toggleDetail(a)">
              {{ expandedId === a.alert_id ? '收起详情' : '详情' }}
            </button>
            <button
              v-if="!a.acked"
              class="ws-button alert-ack"
              :data-alert-ack="a.alert_id"
              @click="onAck(a)"
            >确认</button>
            <button
              v-else
              class="ws-button alert-ack is-on"
              :data-alert-ack="a.alert_id"
              @click="onAck(a, false)"
            >取消确认</button>
          </div>

          <!-- 详情：轮次号等排查信息 -->
          <div v-if="expandedId === a.alert_id" class="alert-card-detail">
            <dl>
              <div><dt>告警 ID</dt><dd>{{ a.alert_id }}</dd></div>
              <div><dt>规则</dt><dd>{{ a.rule_id }}</dd></div>
              <div><dt>末次观测源</dt><dd>{{ a.source_id || '—' }}</dd></div>
              <div><dt>未观测时长</dt><dd>{{ gapText(a) }}</dd></div>
              <!-- 「第 N 轮」放在这里 —— 排查时才需要 -->
              <div v-if="a.trigger_count > 1">
                <dt>触发轮次</dt>
                <dd>第 {{ a.trigger_count }} 轮</dd>
              </div>
              <div v-if="a.speed_mps != null">
                <dt>速度 / 阈值</dt>
                <dd>
                  {{ a.speed_mps.toFixed(2) }} /
                  {{ (a.threshold_mps ?? 0).toFixed(2) }} 米/秒
                </dd>
              </div>
            </dl>
          </div>
        </article>
      </div>
    </section>
  </div>
</template>

<script setup lang='ts'>
import { computed, ref } from 'vue'
import {
  alertList,
  alertStats,
  confirmAlert,
} from '@/water-security/integration/stream-client'
import { useWaterDemo } from '@/water-security/useWaterDemo'

const { store, snapshot } = useWaterDemo()

/** 抽屉是否打开 —— 由 Header 的按钮控制 */
const open = defineModel<boolean>('open', { default: false })

/** 筛选：只看待确认，还是看全部 */
const filter = ref<'pending' | 'all'>('pending')

/** 展开详情的告警 ID —— 同一时刻只展开一条 */
const expandedId = ref<string | null>(null)

/**
 * 可见列表。
 *
 * 【为什么默认只看待确认】
 * 值班时真正要处理的是「还没人管的事」。
 * 已确认的记录仍可通过「全部」标签查看 —— 不删，只是默认收起。
 */
const visible = computed(() => {
  if (filter.value === 'pending') return alertList.filter((a) => !a.acked)
  return alertList
})

/** 告警级别中文标签 */
const SEVERITY_LABEL: Record<string, string> = {
  critical: '严重',
  warning: '警告',
  info: '提示',
}
function severityLabel(s?: string): string {
  return SEVERITY_LABEL[s || 'warning'] ?? '警告'
}

/**
 * 未观测时长 —— 从记录里的两个时刻算出来。
 *
 * 【为什么后端不用再给一个字段】
 * 后端已保证 `first_trigger_ms - last_seen_ms` 恰好等于阈值，
 * 这里直接展示差值即可。
 */
function gapText(a: any): string {
  const gap = (a.first_trigger_ms ?? 0) - (a.last_seen_ms ?? 0)
  if (gap <= 0) return '—'
  return `${(gap / 1000).toFixed(1)} 秒`
}

function close() {
  open.value = false
}

function toggleDetail(a: any) {
  expandedId.value = expandedId.value === a.alert_id ? null : a.alert_id
}

/**
 * 定位目标 —— 选中该目标并让视图跟过去。
 *
 * 【为什么要切到监视视图】
 * 综合态势页是整页工作台，没有场景图层可跟随。
 * 定位的语义是「在场景里找到它」，
 * 所以切到水面/水下视图（水下目标切水下，其余切水面），再打开跟随。
 */
function locate(a: any) {
  store.select(a.target_id)
  const domain = targetDomain(a.target_id)
  store.setMode(domain === 'underwater' ? 'underwater' : 'surface')
  store.follow = true
  // 同时高亮航迹 —— 让用户一眼看到它在哪儿
  store.trackHighlightId = a.target_id
  store.layers.fused_tracks = true
  store.layers.source_tracks = true
  close()
}

/**
 * 取目标的关联域 —— 决定定位到水面还是水下视图。
 *
 * 【为什么在这里现取而不是后端给】
 * 告警记录里没有域字段，但域信息在 bundle 的 targets 里，
 * 而告警的 target_id 是全局的 —— 两者能对上。
 */
function targetDomain(targetId: string): string {
  const t = snapshot.value?.targets?.find((x: any) => x.global_track_id === targetId)
  return t?.domain || 'surface'
}

/**
 * 确认 / 取消确认。
 *
 * 【为什么确认状态会跨视图同步】
 * `confirmAlert` 改的是 `stream-client` 的模块级 reactive 单例，
 * 右侧栏和这个抽屉读的是同一份 —— 所以一边确认，两边同时变。
 * 后端也会通过 WS 推 `alert_ack`，别的客户端同样能看到。
 */
async function onAck(a: any, acked = true) {
  await confirmAlert(a.alert_id, acked)
}

/**
 * 触发时间格式化 —— 回放时刻 → mm:ss。
 *
 * 【为什么不复用右侧栏的 formatTime】
 * 那个函数来自 `useWaterDemo` 的组合式返回值。
 * 这里用最小实现，避免为了一个格式化函数多订阅一份快照。
 */
function formatTime(ms?: number): string {
  if (ms == null) return '—'
  const total = Math.max(0, Math.floor(ms / 1000))
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}
</script>
