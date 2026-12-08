<template>
  <header>
    <h1>水域安防数字孪生平台</h1>
    <p>水域安防·实测回放</p>
    <nav aria-label="视图">
      <button
        v-for="t in tabs"
        :key="t.mode"
        :data-mode="t.mode"
        :aria-pressed="store.mode === t.mode"
        @click="setMode(t.mode)"
      >{{ t.label }}</button>
    </nav>

    <!--
      未确认告警入口 —— 常驻在顶部，所有视图都能用。

      【为什么放在这里而不是右侧栏】
      右侧栏只在「水面监视 / 水下监视」出现，
      综合态势页看不到 —— 而「总览」恰恰最该看到待办。
      顶栏是四个视图共用的位置，所以放这里。

      【数量徽标】
      数字是「待确认」数，不是总数 ——
      值班时关心的是「还有几件事要处理」。

      【高级别高亮】
      有 critical（严重）告警时按钮变红并脉冲，
      不用点开就知道「出事了」。
    -->
    <button
      class="header-alert-btn"
      :class="{ 'has-critical': hasCritical, 'is-open': drawerOpen }"
      :aria-pressed="drawerOpen"
      aria-label="打开实时告警"
      data-action="header-alerts"
      @click="drawerOpen = true"
    >
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path
          d="M12 2a6 6 0 0 0-6 6v3.6L4 15.2V16h16v-.8L18 11.6V8a6 6 0 0 0-6-6zm0 20a2.6 2.6 0 0 0 2.5-2h-5A2.6 2.6 0 0 0 12 22z"
          fill="currentColor"
        />
      </svg>
      <span>未确认告警</span>
      <b v-if="alertStats.unacked" class="header-alert-count">{{ alertStats.unacked }}</b>
    </button>

    <span class="mode-badge">实测回放</span>

    <!-- 告警抽屉 —— 覆盖在当前页面上，不破坏大图布局 -->
    <AlertDrawer v-model:open="drawerOpen" />
  </header>
</template>

<script setup lang='ts'>
import { computed, ref } from 'vue'
import { useWaterStore } from '@/store/water'
import { alertList, alertStats } from '@/water-security/integration/stream-client'
import AlertDrawer from './AlertDrawer.vue'

const store = useWaterStore()
const tabs = [
  { mode: 'overview', label: '综合态势' },
  { mode: 'surface', label: '水面监视' },
  { mode: 'underwater', label: '水下监视' },
  { mode: 'replay', label: '系统管理' },
] as const

/** 告警抽屉是否打开 */
const drawerOpen = ref(false)

/**
 * 有没有高级别（严重）告警。
 *
 * 【为什么要单独算】
 * 「未确认数量」只说明有多少件事要处理，
 * 但「严重」和「警告」需要的反应强度完全不同 ——
 * 后者可以排队处理，前者要立刻看。
 * 所以高亮条件是「有未确认的 critical 告警」，
 * 而不是「有未确认告警」。
 */
const hasCritical = computed(() =>
  alertList.some((a) => !a.acked && a.severity === 'critical'),
)

function setMode(m: any) {
  store.setMode(m)
  store.follow = false
}
</script>
