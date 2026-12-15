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

    <!--
      连接状态指示灯。

      【为什么放顶栏】
      四个视图共用顶栏，而「数据是不是实时的」是所有视图都关心的前提。
      断开时值守人员必须能一眼看出「画面停住了，不是没目标」，
      而不是盯着最后一帧猜。

      【三态 + 暂停】
      · 已连接   绿色，正常
      · 重连中   黄色，显示重试次数与下次等待
      · 离线模式 灰色，用户主动断开，本地回放照常
      断线期间额外标注「数据暂停更新」。
    -->
    <span
      class="conn-badge"
      :class="[`is-${connState.kind}`, { 'is-paused': streamState.paused && connState.kind !== 'offline' }]"
      :title="connState.title"
      data-conn-status
    >
      <i aria-hidden="true"></i>
      <span>{{ connState.label }}</span>
      <b v-if="connState.kind === 'reconnecting' && streamState.retry">×{{ streamState.retry }}</b>
    </span>

    <!-- 告警抽屉 —— 覆盖在当前页面上，不破坏大图布局 -->
    <AlertDrawer v-model:open="drawerOpen" />
  </header>
</template>

<script setup lang='ts'>
import { computed, ref } from 'vue'
import { useWaterStore } from '@/store/water'
import { alertList, alertStats, streamState } from '@/water-security/integration/stream-client'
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

/**
 * 连接状态 → 指示灯文案。
 *
 * 【为什么集中在这里算】
 * 指示灯要在四个视图一致地表达「现在数据是不是实时的」，
 * 文案与配色在模板外算好，模板只负责渲染。
 */
const connState = computed(() => {
  const s = streamState.status
  if (s === 'offline') {
    return {
      kind: 'offline' as const,
      label: '离线模式',
      title: '已停止实时连接，当前为本地回放，不再尝试重连',
    }
  }
  if (s === 'reconnecting' || (streamState.paused && s !== 'live')) {
    const next = streamState.nextRetryMs
      ? `，${Math.ceil(streamState.nextRetryMs / 1000)} 秒后重试`
      : ''
    return {
      kind: 'reconnecting' as const,
      label: streamState.paused ? '数据暂停更新' : '重连中',
      title: `与算法服务的连接已断开，正在自动重连${next}`,
    }
  }
  if (s === 'recovering') {
    return {
      kind: 'reconnecting' as const,
      label: '正在同步',
      title: '已重新连上，正在从后端校准时钟、航迹与告警',
    }
  }
  if (s === 'live') {
    return {
      kind: 'live' as const,
      label: '已连接',
      title: '与算法服务的实时连接正常',
    }
  }
  return {
    kind: 'idle' as const,
    label: '正在连接',
    title: '正在建立与算法服务的连接',
  }
})

function setMode(m: any) {
  store.setMode(m)
  store.follow = false
}
</script>

<style scoped>
/*
  连接状态指示灯。
  mode-badge 原本占右上是「实测回放」，这里把指示灯放它左边，
  两个徽标并排，不互相遮挡。
*/
.conn-badge {
  position: absolute;
  right: 190px;
  top: 26px;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  border: 1px solid #24729e;
  border-radius: 5px;
  padding: 6px 14px;
  background: #043a52;
  font-size: 18px;
  letter-spacing: 1px;
  color: #b3d4eb;
  z-index: 6;
}
.conn-badge i {
  width: 11px;
  height: 11px;
  border-radius: 50%;
  background: #6b91a6;
  box-shadow: 0 0 8px currentColor;
}
.conn-badge.is-live {
  border-color: #24cde2;
  color: #b6f7ff;
}
.conn-badge.is-live i {
  background: #29e6a8;
}
/* 重连中：黄色，并轻微脉冲，提示「不是正常状态」 */
.conn-badge.is-reconnecting {
  border-color: #f3c343;
  color: #ffe36b;
}
.conn-badge.is-reconnecting i {
  background: #f3c343;
  animation: conn-pulse 1.2s ease-in-out infinite;
}
.conn-badge.is-paused {
  border-color: #ff8a4c;
  color: #ffb98a;
}
.conn-badge.is-paused i {
  background: #ff8a4c;
}
.conn-badge.is-offline {
  border-color: #55707f;
  color: #9fb6c3;
}
.conn-badge.is-idle i {
  background: #6b91a6;
}
@keyframes conn-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.25; }
}
</style>
