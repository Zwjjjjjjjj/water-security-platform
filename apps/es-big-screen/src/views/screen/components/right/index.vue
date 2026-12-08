<template>
    <section class="ws-panel">
      <h2 class="ws-panel-title">目标详情</h2>
      <div id="details" class="ws-panel-content">
        <div v-if="!snapshot" class="empty-state">加载中…</div>
        <template v-else-if="current">
          <table class="details-table"><tbody>
            <tr><td>统一编号</td><td class="strong">{{ current.global_track_id }}</td></tr>
            <tr><td>MMSI</td><td>{{ current.mmsi || '—' }}</td></tr>
            <tr><td>目标类型</td><td>{{ current.target_type || '未知' }} · {{ current.association_status === 'confirmed' ? '雷达/AIS 已关联' : '雷达单源' }}</td></tr>
            <!--
              【M6：识别结论】
              类别、状态、置信度全部读后端结论（`current.recognition`），
              前端不自行汇总 detections —— 否则又会出现两套口径。
              没有后端结论时不显示这一行（离线降级）。
            -->
            <tr v-if="current.recognition"><td>识别结论</td><td>
              <span :class="'recog-state is-' + current.recognition.recognition_state">{{ recogStateLabel(current.recognition.recognition_state) }}</span>
              <template v-if="current.recognition.confidence != null">
                · 置信度 {{ (current.recognition.confidence * 100).toFixed(1) }}%
              </template>
              <template v-if="current.recognition.category_source">
                · {{ recogSourceLabel(current.recognition.category_source) }}
              </template>
            </td></tr>
            <!-- 类别更新历史：证明「类别变了但 target_id 没变」 -->
            <tr v-if="current.recognition && current.recognition.category_history && current.recognition.category_history.length > 1">
              <td>类别历史</td>
              <td>
                <span v-for="(h, i) in current.recognition.category_history" :key="i" class="recog-hist">
                  {{ h.category }}<em v-if="i < current.recognition.category_history.length - 1"> → </em>
                </span>
                <em class="recog-note">（编号不变）</em>
              </td>
            </tr>
            <tr><td>数据来源</td><td>{{ sourceLabel(current) }}</td></tr>
            <tr><td>经纬度</td><td>{{ fmtLatLon(current) }}</td></tr>
            <tr><td>站心坐标</td><td>东 {{ current.east_m?.toFixed(1) }}米 / 北 {{ current.north_m?.toFixed(1) }}米</td></tr>
            <tr><td>距离/方位</td><td>{{ current.range_m?.toFixed(1) ?? '—' }}米 / {{ current.bearing_deg?.toFixed(2) ?? '—' }}°</td></tr>
            <tr><td>速度/艏向</td><td>{{ current.speed_mps?.toFixed(2) ?? '—' }}米/秒 / {{ current.course_deg != null ? current.course_deg.toFixed(1) + '°' : '—' }}</td></tr>
            <tr><td>观测更新</td><td>{{ current.utc || '—' }}</td></tr>
          </tbody></table>
          <!-- 数据可信度：把「这条信息来自哪、现在是什么状态」讲清楚。
               融合结果 / 雷达单测 / AIS 快照 / 预测维持，用不同标记区分，
               避免把预测值当成实测值来看。 -->
          <div class="credibility" :class="credibilityClass">
            <span class="credibility-badge">{{ credibilityLabel }}</span>
            <span class="credibility-desc">{{ credibilityDesc }}</span>
          </div>
          <div class="detail-actions">
            <button
              class="ws-button"
              data-action="locate"
              :class="{ 'is-on': store.follow }"
              :aria-pressed="store.follow"
              :title="store.follow ? '正在跟随当前目标，再次点击取消跟随' : '让视图跟随当前目标'"
              @click="toggleFollow"
            ><img src="/water-security/assets/icons/location.svg" alt="" />{{ store.follow ? '取消跟随' : '定位目标' }}</button>
            <button
              class="ws-button"
              data-action="track"
              :class="{ 'is-on': trackHighlight }"
              :aria-pressed="trackHighlight"
              :title="trackHighlight ? '已高亮当前目标的完整航迹，再次点击取消' : '高亮当前目标的完整航迹'"
              @click="toggleTrackHighlight"
            ><img src="/water-security/assets/icons/track.svg" alt="" />{{ trackHighlight ? '隐藏轨迹' : '查看轨迹' }}</button>
          </div>
        </template>
        <div v-else class="empty-state">当前回放时刻没有该目标。</div>
      </div>
    </section>
    <section class="ws-panel sonar-panel">
      <h2 class="ws-panel-title">量测信息 · R01</h2>
      <div class="ws-panel-content">
        <div v-if="!current" class="empty-state">当前回放时刻没有该目标。</div>
        <template v-else>
          <table class="details-table"><tbody>
            <tr><td>量测种类</td><td>{{ kindLabel(current) }}</td></tr>
            <tr><td>距离/方位</td><td>{{ current.range_m?.toFixed(1) ?? '—' }}米 / {{ current.bearing_deg?.toFixed(2) ?? '—' }}°</td></tr>
            <tr><td>平台航向</td><td>固定岸基站，站心坐标换算不含平台航向</td></tr>
            <tr><td>数据时刻</td><td>{{ current.utc || '' }}</td></tr>
          </tbody></table>
          <div class="frame-meta"><span>站址 北纬37.53297°，东经121.4199°</span><span>真北方位基准</span></div>
        </template>
      </div>
    </section>
    <section class="ws-panel sensor-panel">
      <h2 class="ws-panel-title">传感器状态</h2>
      <div class="ws-panel-content">
        <!--
          三类传感器的工作状态。

          【为什么放在右侧面板而不是地图上】
          地图上已经有传感器的动效（扫描扇面 / 接收脉冲 / 视场锥），
          那是「空间位置」的表达；
          这里给出的是「工作状态」的表达 ——
          是否在线、当前在探测什么、覆盖率多少。
          两层信息互补，不重复。
        -->
        <div v-for="s in sensorStatus" :key="s.id" class="sensor-row" :class="'sensor-row--' + s.kind">
          <span class="sensor-dot" />
          <div class="sensor-main">
            <div class="sensor-head">
              <strong>{{ s.name }}</strong>
              <span class="sensor-badge">{{ s.kindLabel }}</span>
            </div>
            <div class="sensor-meta">{{ s.meta }}</div>
          </div>
        </div>
        <div class="frame-meta">
          <span>传感器位置为场景示意</span>
          <span>未与实测 ENU 配准</span>
        </div>
      </div>
    </section>
    <section class="ws-panel events-panel">
      <h2 class="ws-panel-title">事件提示</h2>
      <div id="events" class="ws-panel-content">
        <button v-for="e in lastEvents" :key="e.event_id" class="event-row" :class="{ warning: e.level === 'warning' }" :data-event="e.event_id" @click="jumpEvent(e)">
          <span class="event-time">{{ formatTime(e.time_ms) }}</span>
          <strong>{{ e.title }}</strong>
          <small>{{ e.description }}</small>
        </button>
        <div v-if="!lastEvents.length" class="empty-state">暂无事件</div>
      </div>
    </section>

    <!-- ===================================================================
         告警（M7）—— 服务端判定的实时告警，带人工确认
         ===================================================================
         【为什么单独一个面板，不混进「事件提示」】
         事件提示是 bundle 里的**静态事件**（回放数据自带）。
         告警是**服务端实时判定**产生的，两者来源与生命周期都不同：
         - 事件不可确认，告警必须能确认
         - 事件不落盘，告警的确认状态要跨重启恢复
         混在一起会让「哪些能点确认」变得不清楚。

         【确认状态从哪来】
         页面加载时用 `GET /api/alerts` 拉全量（含已确认），
         之后由 WS 推 `alert` / `alert_ack` 增量更新。
         所以刷新页面后确认状态还在 —— 那是后端落盘的结果。
    -->
    <section class="ws-panel alerts-panel">
      <h2 class="ws-panel-title">
        实时告警
        <span v-if="alertStats.unacked" class="alert-badge">{{ alertStats.unacked }}</span>
      </h2>
      <div id="alerts" class="ws-panel-content">
        <div v-for="a in alerts" :key="a.alert_id" class="alert-row" :class="[a.severity, { acked: a.acked }]">
          <!--
            列表三要素：级别 / 目标 / 触发时间。
            「第 N 轮」收进详情 —— 它是**排查时**才要的信息，
            放在列表里会跟级别和目标抢注意力。
            轮次号保留在告警记录里（trigger_count），
            抽屉的「详情」里能看。
          -->
          <div class="alert-head">
            <span class="alert-label">{{ a.label }}</span>
            <span class="alert-target">{{ a.target_id }}</span>
            <span class="alert-state">{{ a.acked ? '已确认' : '待确认' }}</span>
          </div>
          <div class="alert-msg">{{ a.message }}</div>
          <div class="alert-foot">
            <span class="alert-time">{{ formatTime(a.first_trigger_ms) }}</span>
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
        </div>
        <div v-if="!alerts.length" class="empty-state">暂无告警</div>
      </div>
    </section>
</template>

<script setup lang='ts'>
import { computed, watch } from 'vue'
import { useWaterDemo } from '@/water-security/useWaterDemo'
import { alertList, alertStats, confirmAlert } from '@/water-security/integration/stream-client'
const { store, snapshot, seek, formatTime } = useWaterDemo()
const current = computed(() => snapshot.value?.targets?.find((t: any) => t.global_track_id === store.selectedTargetId))
const lastEvents = computed(() => (snapshot.value?.events || []).slice(-2).reverse())

/**
 * 告警列表 —— 直接用 stream-client 的 reactive 数组。
 *
 * 【为什么不在这里再包一层 computed】
 * `alertList` 本身就是 reactive，模板里直接用就能响应。
 * 再包一层反而多一次无谓的解包，还容易让人误以为要在这里做筛选。
 */
const alerts = alertList

/**
 * 识别状态的中文标签。
 *
 * 【为什么状态要说人话】
 * 界面给的是值班人员看，不是给开发者看。
 * `identified` / `unknown` / `ambiguous` 直接摆出来没有信息量。
 */
const RECOG_STATE_LABEL: Record<string, string> = {
  identified: '已识别',
  unknown: '未知',
  ambiguous: '存疑',
}

function recogStateLabel(state?: string) {
  if (!state) return '—'
  return RECOG_STATE_LABEL[state] ?? state
}

/** 类别来源的中文标签 */
const RECOG_SOURCE_LABEL: Record<string, string> = {
  registry: '注册表',
  detection: '检测汇总',
  none: '—',
}

function recogSourceLabel(source?: string) {
  if (!source) return '—'
  return RECOG_SOURCE_LABEL[source] ?? source
}

/**
 * 确认告警。
 *
 * 【为什么失败要提示而不是静默】
 * 确认失败可能是「告警已过期」（旧页面点了新一轮之前的告警）。
 * 静默失败的话用户会以为确认成功，实际没生效 ——
 * 界面在骗人。所以必须把后端的错误显示出来。
 */
async function onAck(a: any, acked = true) {
  const ok = await confirmAlert(a.alert_id, acked)
  if (!ok) {
    window.alert('确认失败：该告警可能已过期（目标恢复后再次超速会开启新一轮告警）。')
  }
}

/**
 * 「查看轨迹」—— 高亮当前选中目标的**完整航迹**。
 *
 * 【为什么不能只设 `store.layers.fused_tracks = true`】
 * 那个开关默认就是 `true`，点了等于没点 —— 这是「查看轨迹没有作用」的原因。
 * 用户按下这个按钮，期待的是「把当前这条船的航迹单独拎出来看清楚」。
 *
 * 【当前做法】
 * 1. 强制打开「融合航迹」图层（万一被关掉了）；
 * 2. 置 `trackHighlight` 标记 —— 场景层据此把该目标的航迹
 *    加粗、高亮、置顶，其余目标的航迹淡出；
 * 3. 再次点击取消高亮，恢复全量显示。
 */
const trackHighlight = computed(() => store.trackHighlightId != null)

function toggleTrackHighlight() {
  /* 高亮已打开 → 关闭；否则高亮当前选中目标 */
  store.trackHighlightId = trackHighlight.value ? null : store.selectedTargetId
  /* 确保两层航迹图层是打开的（用户可能之前关掉了） */
  store.layers.fused_tracks = true
  store.layers.source_tracks = true
}

/** 切换选中目标时，高亮跟随到新目标（而不是留在旧目标上） */
watch(() => store.selectedTargetId, (id) => {
  if (store.trackHighlightId != null) store.trackHighlightId = id
})

/**
 * 「定位目标」—— 让视图跟随当前选中的目标。
 *
 * 【为什么不能只写 `store.follow = true`】
 * 原来这个按钮就是 `store.follow = true`，但：
 *   · 若 `store.follow` 本来就是 true（用户在顶部操作条打开过），
 *     再点这个按钮是 **no-op** —— 什么都不会发生，
 *     用户以为按钮坏了；
 *   · 顶部开关打开时，场景内的取景模式由 store 决定，
 *     但按钮无法保证「此刻镜头确实在这个目标上」。
 *
 * 【现在的做法】
 * 1. 若已在跟随 → 关闭跟随（按钮变成可切换的「取消跟随」）；
 * 2. 若未在跟随 → 打开跟随；场景层监听 `props.follow` 变化后
 *    会立即按当前目标重新取景，镜头立刻跟过去。
 *
 * 场景层已实现「切换目标时视图跟上去」，
 * 因此打开跟随后，用户再点别的目标，镜头会自动切过去。
 */
function toggleFollow() {
  store.follow = !store.follow
}
/**
 * 感知来源编号 → 中文名。
 *
 * 【为什么声纳要按前缀处理】
 * 水下有**三个**独立声纳站（S01 / S02 / S03），
 * 写死 `S01: '声纳'` 会让 S02 / S03 原样露出英文编号，
 * 且三个站会被显示成同一个名字。
 * 这里按前缀匹配，输出「声纳 S01 / 声纳 S02 / 声纳 S03」。
 */
const nameMap: Record<string, string> = { R01: '雷达', A01: 'AIS', E01: '光电' }

function sourceName(id: string): string {
  if (nameMap[id]) return nameMap[id]
  if (/^S\d+$/.test(id)) return `声纳 ${id}`
  return id
}

/**
 * 三类传感器的状态摘要。
 *
 * 【状态是「真实算出来」的，不是写死的】
 * · 雷达：统计当前**在雷达单源目标**（`kind === 'radar_detected'`）的数量；
 * · AIS ：统计当前**有 AIS 关联**（`sources` 含 `A01`）的目标数量；
 * · 光电：统计当前**被选中/高亮关注**的目标（选中目标落在光电监视方向）。
 *
 * 这样传感器面板与目标面板的数据是自洽的 ——
 * 面板上的数字直接来自当前回放时刻的真实目标集合，
 * 不会和地图上的目标对不上。
 */
const sensorStatus = computed(() => {
  const targets = snapshot.value?.targets || []
  const radarOnly = targets.filter((t: any) => t.kind === 'radar_detected')
  const aisLinked = targets.filter((t: any) => (t.sources || []).includes('A01'))
  const focused = current.value

  return [
    {
      id: 'RADAR-01',
      kind: 'radar',
      kindLabel: '雷达',
      name: '岸基雷达站',
      meta: radarOnly.length
        ? `主动扫描中 · 独立探测 ${radarOnly.length} 个目标`
        : '主动扫描中 · 暂无独立探测目标',
    },
    {
      id: 'AIS-01',
      kind: 'ais',
      kindLabel: 'AIS',
      name: 'AIS 岸台',
      meta: aisLinked.length
        ? `被动接收中 · 已关联 ${aisLinked.length} 个目标`
        : '被动接收中 · 暂无关联目标',
    },
    {
      id: 'EO-01',
      kind: 'eo',
      kindLabel: '光电',
      name: '光电转塔',
      meta: focused
        ? `云台跟踪中 · 当前锁定 ${focused.global_track_id}`
        : '云台巡航中 · 未指定跟踪目标',
    },
  ]
})
function sourceLabel(t: any) { return (t.sources || []).map((s: string) => sourceName(s)).join('、') }
function fmtLatLon(t: any) {
  const lat = t.lat ?? t.latitude_deg
  const lon = t.lon ?? t.longitude_deg
  if (lat == null || lon == null) return '—'
  return `北纬${Number(lat).toFixed(5)}°，东经${Number(lon).toFixed(5)}°`
}
function jumpEvent(e: any) {
  store.playing = false
  seek(e.time_ms)
  if (e.target_id) store.select(e.target_id)
}

/**
 * 量测种类 → 中文说明。
 *
 * 【为什么要区分】
 * 「雷达独立检测」和「AIS 快照关联」的可信度不一样：
 * 前者是本站雷达单独发现（可能有杂波、航迹未确认）；
 * 后者是 AIS 身份已确认（位置可信，但更新周期取决于目标上报）。
 * 界面上不区分，用户会把两者当成同等可信的实测。
 */
function kindLabel(t: any): string {
  switch (t.kind) {
    case 'radar_detected': return '雷达独立检测（未关联 AIS）'
    case 'ais_associated': return 'AIS 快照关联'
    case 'fused': return '多源融合航迹'
    case 'predicted': return '预测位置（外推）'
    default: return t.kind || '—'
  }
}

/**
 * 数据可信度标记。
 *
 * 【判定顺序】
 * 1. 预测状态（`update_status === 'predicted'`）：位置是外推出来的，
 *    不是新观测 —— 风险最高，单独提示。
 * 2. 融合结果（多源）：两个以上来源交叉验证，可信度高。
 * 3. 单源实测：有新观测，但来源单一。
 * 4. 其余：未知状态。
 */
const credibility = computed(() => {
  const t = current.value
  if (!t) return { label: '—', desc: '无目标数据', cls: 'is-unknown' }
  const status = t.update_status || t.kind || ''
  const sources: string[] = t.sources || []
  if (status === 'predicted' || t.predicted === true) {
    return { label: '预测维持', desc: '暂无新观测，位置为航迹外推值', cls: 'is-predicted' }
  }
  if (sources.length >= 2) {
    return { label: '多源融合', desc: `雷达与 AIS 交叉验证，观测更新于 ${t.utc || '—'}`, cls: 'is-fused' }
  }
  if (sources.length === 1) {
    return { label: '单源实测', desc: `仅 ${sourceName(sources[0])} 单源观测，观测更新于 ${t.utc || '—'}`, cls: 'is-single' }
  }
  return { label: '状态未知', desc: '未标注观测来源', cls: 'is-unknown' }
})
const credibilityLabel = computed(() => credibility.value.label)
const credibilityDesc = computed(() => credibility.value.desc)
const credibilityClass = computed(() => credibility.value.cls)
</script>
