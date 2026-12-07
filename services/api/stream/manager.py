"""流管理器 —— 把缓冲、发布器、时钟、回放源串成一条流水线。

【线程模型 —— 这是本模块最关键的设计】
```
┌──────────────────┐   ┌──────────────────┐   ┌──────────────────┐
│ 观测生产线程      │   │ tick 线程         │   │ WS 端点(event loop)│
│ (daemon thread)  │   │ (daemon thread)  │   │                  │
│                  │   │                  │   │  await queue.get │
│ 推进时钟 → 取观测 │   │ 推进时钟 → 发 tick│   │  → send_json     │
│ → publish        │   │                  │   │                  │
└────────┬─────────┘   └────────┬─────────┘   └────────┬─────────┘
         │                      │                      │
         └──────────► Publisher（线程安全）◄──────────┘
```

**为什么观测生产和 tick 要分两个线程**
如果放同一个线程，观测生产一慢（比如 bundle 冷组装 1.5s），
tick 就被拖住 —— 前端拿不到校准信号，播放头开始漂移。
分开之后，tick 永远 1 秒一次，与观测生产快慢无关。

**为什么 build_bundle() 必须在线程池里**
`build_bundle()` 是**同步阻塞**函数（读十几个 CSV，冷路径约 1.5 s）。
如果在 event loop 里直接调，整个 FastAPI 服务会**卡住 1.5 秒** ——
所有 WebSocket 连接都跟着停摆。

所以：所有 bundle 组装都走 `run_in_threadpool`（Starlette 自带，
底层是 anyio 的线程池），event loop 永不阻塞。

**这一点是可验收的**：「冷路径组装期间服务仍能处理连接」——
见 `scripts/verify_stream.py` 的用例 C。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional

from starlette.concurrency import run_in_threadpool

from .buffer import ObservationBuffer
from .clock import StreamClock
from .protocol import DEFAULT_BUFFER_SIZE, DEFAULT_QUEUE_SIZE, MsgType, Observation
from .publisher import Publisher
from .replay_source import ReplaySource

logger = logging.getLogger("water-security.stream")


class StreamManager:
    """流式回放管理器 —— 单例。

    【为什么是单例】
    发布器和时钟都是**全局状态**：
    「所有客户端看到同一条流」要求发布器全局唯一。
    首版单进程部署，单例足够。
    将来要多进程时，这个模块要换成 Redis Pub/Sub —— 接口边界已经留好了
    （`publish()` / `subscribe()` 是唯一出入口）。
    """

    def __init__(
        self,
        publisher: Optional[Publisher] = None,
        clock: Optional[StreamClock] = None,
        buffer: Optional[ObservationBuffer] = None,
        loop: bool = True,
    ) -> None:
        self.publisher = publisher or Publisher(max_queue_size=DEFAULT_QUEUE_SIZE)
        self.clock = clock or StreamClock()
        self.buffer = buffer or ObservationBuffer(maxlen=DEFAULT_BUFFER_SIZE)

        #: 是否循环回放 —— 播完一轮自动从头再来
        #:
        #: 【为什么默认循环】
        #: 演示场景需要画面**一直动**。
        #: 不循环的话，第一轮播完（302 s ÷ 10× ≈ 30 s 墙钟）
        #: 之后前端就再也收不到观测 —— 表现为「过一会儿画面不动了」，
        #: 很容易被误判成「后端挂了」。
        #:
        #: 【为什么叫 `loop_replay` 而不是 `loop`】
        #: 本类里 `self._loop` 是 **asyncio event loop**（见下方声明）。
        #: 两个都叫 loop 极易看错 —— 一个是「事件循环」，一个是「回放循环」。
        self.loop_replay = loop

        self._source: Optional[ReplaySource] = None
        self._threads: List[threading.Thread] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # -- 运行统计（验收要看的指标）--
        self._observations_published = 0
        self._ticks_published = 0
        self._first_obs_at: Optional[float] = None
        #: 回放起点（monotonic）—— 观测循环用它推算数据集时间
        self._started_at: Optional[float] = None
        #: 回放起点（wall clock）—— 仅用于日志/统计展示
        self._started_at_wall: Optional[float] = None
        #: 观测发布延迟统计（观测进入缓冲 → 进入订阅者队列）
        self._latencies_ms: List[float] = []
        #: 注册表声明的目标结束时刻缓存
        #:
        #: 【为什么要缓存】
        #: 它每 tick 都要用一次（每秒），而读文件 + 解析 JSON
        #: 对一个**每轮都不变**的静态配置来说太浪费。
        #: 回放循环重置时不需要清 —— 注册表不随回放变化。
        self._registry_end_cache: Optional[Dict[str, int]] = None

    # -- 生命周期 -----------------------------------------------------------

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定 event loop（启动时调用一次）。"""
        self._loop = loop
        self.publisher.bind_loop(loop)

    async def prepare_source(self, dataset: str, speedup: float = 10.0) -> int:
        """组装 bundle 并建立回放源。

        【关键：必须在线程池里做】
        `build_bundle()` 冷路径约 1.5 s。
        直接在 event loop 里调会**冻结整个服务**。
        `run_in_threadpool` 把阻塞调用挪到工作线程，event loop 继续服务其他请求。
        """
        from ..adapters.bundle_builder import build_bundle
        from ..cache import build_cached

        t0 = time.time()
        # build_cached 内部有缓存；首次调用会真的组装
        bundle = await run_in_threadpool(build_cached, dataset, 0)
        elapsed = time.time() - t0

        source = ReplaySource.from_bundle(dataset, bundle, speedup=speedup)
        duration = int((bundle.get("scene") or {}).get("duration_ms") or 0)

        with self._lock:
            self._source = source
        self.clock.set_duration(duration)
        # 时钟与观测源同速 —— 否则 tick 报的时刻与实际观测对不上
        self.clock.set_speed(speedup)

        logger.info(
            "回放源就绪：dataset=%s 观测=%d 条 时长=%.1fs 组装耗时=%.2fs 加速比=%.1fx",
            dataset,
            source.total,
            duration / 1000.0,
            elapsed,
            speedup,
        )
        return source.total

    def start(self, dataset: str = "mtdsp_0305", speedup: float = 10.0,
              tick_interval_ms: int = 1000) -> None:
        """启动观测生产线程与 tick 线程。"""
        with self._lock:
            if self._threads:
                return
            self._stop.clear()

        obs_thread = threading.Thread(
            target=self._observation_loop,
            args=(dataset, speedup),
            name="stream-observation",
            daemon=True,
        )
        tick_thread = threading.Thread(
            target=self._tick_loop,
            args=(tick_interval_ms,),
            name="stream-tick",
            daemon=True,
        )
        self._threads = [obs_thread, tick_thread]
        # 【必须在线程启动前设定】
        # 观测线程一启动就可能读 `_started_at`。
        # 若在线程启动后才赋值，线程会读到 None 或过期值，
        # 导致 `target_time_ms` 算错 —— 表现为「一条观测都不发」。
        self._started_at = time.monotonic()
        self._started_at_wall = time.time()
        for t in self._threads:
            t.start()
        logger.info("流式回放已启动：dataset=%s 加速比=%.1fx", dataset, speedup)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads = []

    # -- 观测生产 -----------------------------------------------------------

    def _observation_loop(self, dataset: str, speedup: float) -> None:
        """观测生产线程。

        【为什么用「按墙钟推数据集时间」而不是「按条数发」】
        按条数发的话，客户端收到消息的速率与数据集时间脱节 ——
        播放头走到 60s 时，客户端可能才收到 3s 的数据。
        按数据集时间发，才能保证「播放头在哪，观测就到哪」。

        【循环节拍】
        目标：每 50ms 推进一步（20fps 的观测粒度足够，
        比前端 60fps 画布低但比人眼感知快）。
        加速比高时每步的观测会变多，一次性发布完即可。
        """
        stream_id = self.clock.stream_id
        step_ms = 50

        while not self._stop.is_set():
            with self._lock:
                source = self._source

            if source is None:
                self._stop.wait(0.1)
                continue

            now = time.monotonic()
            # 会话时间按加速比推进
            #
            # 【必须用 monotonic】
            # `_started_at` 也是 monotonic 取的。
            # 若这里用 `time.time()` 而那里用 `time.monotonic()`，
            # 两个时钟的纪元不同（unix epoch vs 开机时长），
            # 相减会得到一个**毫无意义的巨大值**，
            # 于是 `target_time_ms` 远超数据集时长 → 一条观测都不发。
            elapsed_real_ms = (now - self._started_at) * 1000.0 * speedup
            target_time_ms = int(elapsed_real_ms)

            due = source.due(target_time_ms)
            if due:
                t0 = time.perf_counter()
                for obs in due:
                    self.buffer.append(obs)
                    self.publisher.publish_observation(obs, stream_id)
                    self._observations_published += 1
                    if self._first_obs_at is None:
                        self._first_obs_at = time.time()
                    # -- 告警判定 --
                    #
                    # 【为什么挂在观测发布路径上】
                    # 告警必须由**服务端**判定：
                    # 前端各自判定会出现「同一时刻不同浏览器看到不同告警」，
                    # 而且前端可能没连上 → 告警漏发。
                    #
                    # 【为什么与 WS 解耦】
                    # 这里不依赖任何 WebSocket 连接 ——
                    # 没人连着时告警照样产生、照样落盘。
                    # 前端连上来时用 `GET /api/alerts` 拉全量。
                    self._run_alert_rules(obs, stream_id)
                latency = (time.perf_counter() - t0) * 1000.0
                self._latencies_ms.append(latency)
                if len(self._latencies_ms) > 500:
                    self._latencies_ms = self._latencies_ms[-500:]
            else:
                # 没有新观测 —— 检查是否播完
                #
                # 【判定条件只认「源已耗尽」】
                # 早期版本还要求 `clock.session.is_finished()`，
                # 结果循环**永远不触发**：
                # 时钟按 1× 走（302 s 墙钟），而源按 10× 推进（30 s 墙钟），
                # 两者永远对不齐 —— 源早就跑完了，时钟才走到 1/10。
                # 判定「这一轮播完」的**唯一可靠依据**是源游标耗尽，
                # 时钟只是对外播报当前时刻，不参与生命周期判定。
                if source.cursor >= source.total:
                    if self.loop_replay:
                        # 【循环回放】
                        # 演示场景需要画面**一直动**。
                        # 播完一轮就重置游标与时钟，从头再来。
                        # 不这么做的话，第一轮播完（302 s ÷ 10× ≈ 30 s 墙钟）
                        # 之后前端就再也收不到观测了 ——
                        # 表现是「过一会儿画面不动了」。
                        source.reset()
                        self.clock.reset(0)
                        self._started_at = time.monotonic()
                        # 【终点最后一次判定】
                        # 回放终点是**判定「目标丢失」最关键的时刻** ——
                        # 一个目标最后一次观测在 280 s、阈值 30 s，
                        # 那它在 310 s 才「丢失」，而数据集只到 302 s。
                        # 若先重置时钟再判定，这个目标就永远不会被报出来。
                        #
                        # 所以顺序必须是：
                        #   ① 用**终点时刻**做最后一次判定
                        #   ② 再重置本轮状态
                        #
                        # 注意：终点时刻要用**数据集时长**，
                        # 不能用 `clock.current_time_ms()` ——
                        # 时钟可能还没走到终点就发现源耗尽了。
                        self._final_lost_check(stream_id)
                        # 【重建回放判定状态】
                        # 回放时间轴归零 → 数据集时间会往回走。
                        # 若不清引擎状态，`last_trigger_ms` 还留着上一轮的大时间戳，
                        # 新一轮的 `elapsed` 变成负数 → 永远小于冷却期
                        # → **这一轮再也不会触发告警**。
                        #
                        # 【注意】重置只影响**规则的运行状态**，
                        # 已产生、已确认的告警记录继续持久化在 `alerts.json`。
                        self._reset_alert_state()
                        logger.info(
                            "回放一轮结束（本轮 %d 条观测），开始下一轮",
                            self._observations_published,
                        )
                        # 每轮重新计数 —— 否则这个数字只反映**首轮**，
                        # 会被误读成「后面几轮没发数据」
                        self._observations_published = 0
                    else:
                        # 【非循环模式：终点也要做最后一次判定】
                        self._final_lost_check(stream_id)
                        logger.info("回放结束：共发布 %d 条观测", self._observations_published)
                        self._stop.wait(0.2)
                        break

            self._stop.wait(step_ms / 1000.0)

    def _final_lost_check(self, stream_id: str) -> None:
        """回放终点做最后一次目标丢失判定。

        【为什么要单独一个方法】
        终点判定有两个特别之处：
        1. 用**数据集时长**作为「当前回放时刻」，
           而不是时钟的当前值 —— 时钟可能还没走到终点
           （源耗尽与时钟推进是两条独立的路径）；
        2. 必须在 `reset_replay_state()` **之前**做 ——
           重置会把「最后观测时刻」的基线清掉，
           之后再判定就没有基线可比了。

        【为什么终点判定很重要】
        丢失阈值是「距上次观测超过 N 秒」。
        数据集在 302 s 结束，而一个目标的最后一次观测可能在 280 s。
        若阈值是 30 s，那它要到 310 s 才「丢失」—— 超出数据集了。
        终点判定正是为了让这种情况**在终点那一刻**被正确报出来，
        而不是永远沉默。
        """
        try:
            from ..alerts.service import alert_service

            duration_ms = self.clock.session.duration_ms
            if duration_ms <= 0:
                return
            # 【必须确认本轮真的播过】
            # 源在回放**还没开始**时就可能看起来「已耗尽」
            # （比如启动时游标就是 0，而 total 也是 0 的边界情况，
            #  或者冷组装后第一次循环）。
            # 此时一条观测都没发出去，
            # 判定「所有目标都丢失」是彻底错误的 ——
            # 基线全是 None，差值算出来是「数据集全长」。
            if self._observations_published <= 0:
                logger.debug("本轮尚未发布任何观测，跳过终点丢失判定")
                return
            engine = alert_service.engine
            produced = engine.check_lost(duration_ms, self._registry_ends())
            for rec in produced:
                self._publish_alert(rec, stream_id)
        except Exception as exc:  # pragma: no cover
            logger.warning("终点目标丢失判定失败（已忽略）：%s", exc)

    def _flush_alerts(self) -> None:
        """按节流间隔把告警的批量更新落盘。"""
        try:
            from ..alerts.service import alert_service

            alert_service.store.maybe_flush()
        except Exception as exc:  # pragma: no cover
            logger.warning("告警批量落盘失败（已忽略）：%s", exc)

    def _reset_alert_state(self) -> None:
        """重建回放判定状态 —— 回放跳转/循环时调用。"""
        try:
            from ..alerts.service import alert_service

            alert_service.engine.reset_replay_state()
        except Exception as exc:  # pragma: no cover
            logger.warning("告警状态重建失败（已忽略）：%s", exc)

    # -- 告警 ---------------------------------------------------------------

    def _run_alert_rules(self, obs: Observation, stream_id: str) -> None:
        """跑一遍告警规则，把新产生的告警推给客户端。

        【为什么用「尽力而为」而不是让异常冒泡】
        告警是**辅助功能**，不该因为它出错就拖垮观测生产。
        规则本身出错时记录日志、继续推观测 ——
        观测是主线，告警是支线。
        """
        try:
            from ..alerts.service import alert_service

            engine = alert_service.engine
            produced = engine.observe(obs)
            # 【目标丢失的基线更新】
            # 与速度规则**分开** —— 速度规则是「这条观测本身超阈了没」，
            # 目标丢失是「这个目标最近还见不见得到」。
            # 后者只要看到目标就更新基线，与速度无关。
            engine.observe_lost(obs)
            for rec in produced:
                self._publish_alert(rec, stream_id)
        except Exception as exc:  # pragma: no cover
            logger.warning("告警判定失败（已忽略）：%s", exc)

    def _publish_alert(self, rec: Any, stream_id: str) -> None:
        """推送一条新告警，并告知客户端哪些旧告警被它取代。

        【为什么要带上「被取代的旧告警 ID」】
        回放每 30 秒一轮，每轮同一目标都会产生一条新告警。
        客户端若只收到新告警，它无法知道**哪条旧告警该从列表里移除** ——
        只能自己按 (rule_id, target_id) 去猜。
        而客户端上可能还显示着别处带来的旧记录，猜错就误删别人的告警。

        所以服务端直接把「这条新告警取代了谁」一起推过去，
        客户端照单移除即可 —— 服务端是唯一权威。

        【为什么旧告警不删而要「标记」】
        见 `AlertStore.supersede_others` 的说明。
        """
        try:
            from ..alerts.service import alert_service

            payload = rec.to_dict()
            superseded = alert_service.store.find_superseded_by(rec.alert_id)
            if superseded:
                payload["superseded_alert_ids"] = [r.alert_id for r in superseded]
                # 一并带上被取代者的轮次 —— 客户端可以显示「第 N 轮」
                payload["trigger_count"] = rec.trigger_count
            self.publisher.publish(MsgType.ALERT, payload, stream_id)
        except Exception as exc:  # pragma: no cover
            logger.warning("告警推送失败（已忽略）：%s", exc)

    def _check_lost_alerts(self, stream_id: str) -> None:
        """按服务端权威回放时钟检查目标丢失。

        【为什么在 tick 线程里做】
        目标丢失是**时间驱动**的判定 —— 没有新观测时它也要继续检查
        （「这个目标已经 40 秒没出现了」这句话，
        只有在**没有**观测的时候才有意义）。

        而 tick 线程每秒跑一次，用的正是**权威回放时刻**：
        - 暂停时 `clock.advance()` 不推进 → 差值不变 → 不误报
        - 倍速时回放时刻按数据时间推进 → 阈值语义正确
        - 观测线程里做的话，暂停/倍速的语义会变得含糊

        【为什么不在观测线程里做】
        观测线程只在有新观测时才跑。回放末尾目标停止更新后，
        观测线程就不再有动静 —— 恰好是最需要判定丢失的时候，
        反而不会触发。
        """
        try:
            from ..alerts.service import alert_service

            engine = alert_service.engine
            # 【用时钟的当前时刻，不用观测的时刻】
            # 观测时刻是「最后一条观测的数据集时刻」，
            # 权威回放时刻是「现在播放到哪儿了」——
            # 判定式要用后者。
            now_ms = self.clock.current_time_ms()
            produced = engine.check_lost(now_ms, self._registry_ends())
            for rec in produced:
                self._publish_alert(rec, stream_id)
        except Exception as exc:  # pragma: no cover
            logger.warning("目标丢失判定失败（已忽略）：%s", exc)

    def _registry_ends(self) -> Dict[str, int]:
        """取注册表声明的目标结束时刻 —— 用于区分「正常离场」与「意外丢失」。

        【为什么要这个】
        T005 只活到 77 s。回放走到 77 s 之后再也看不到它 ——
        但注册表**声明**了它的结束时刻，
        所以那是「正常离场」而不是「丢了」。
        不区分的话，规则会在每次回放到 77 s 之后报一条假告警。
        """
        if self._registry_end_cache is not None:
            return self._registry_end_cache

        ends: Dict[str, int] = {}
        try:
            from ..config import registry

            paths = registry.paths(registry.default())
            if paths.config_registry.exists():
                with paths.config_registry.open("r", encoding="utf-8") as f:
                    payload = json.load(f)
                for item in payload.get("targets", {}).get("items", []) or []:
                    gid = item.get("global_track_id")
                    end = item.get("active_until_ms")
                    if gid and end is not None:
                        ends[gid] = int(end)
        except Exception as exc:  # pragma: no cover
            logger.warning("读取注册表结束时刻失败（已忽略）：%s", exc)
            ends = {}

        self._registry_end_cache = ends
        return ends

    # -- tick ---------------------------------------------------------------

    def _tick_loop(self, tick_interval_ms: int) -> None:
        """tick 线程 —— 每秒广播一次权威回放时刻。

        【为什么 tick 独立成线程】
        观测生产可能因冷组装而卡顿。
        tick 必须**稳定** —— 它是前端播放头的校准信号，
        抖动会让画面上的时间轴看起来忽快忽慢。
        """
        stream_id = self.clock.stream_id
        interval = tick_interval_ms / 1000.0
        next_at = time.monotonic()

        while not self._stop.is_set():
            next_at += interval
            try:
                # 【时钟必须与观测源同速】
                # 观测源按 `speedup` 推进（10× 时 302 s 数据集 ≈ 30 s 墙钟），
                # 而时钟默认是 1×（302 s 墙钟）。
                # 两者不同速 → tick 报出的时刻与实际推送的观测**对不上**，
                # 前端按 tick 校准播放头就会偏。
                self.clock.advance()
                self.publisher.publish_tick(self.clock.current_time_ms(), stream_id)
                self._ticks_published += 1
                # 【目标丢失判定】
                # 用权威回放时刻 + 服务端时钟推进 ——
                # 暂停时不推进（不计时），倍速时按数据时间累计。
                self._check_lost_alerts(stream_id)
                # 批量落盘 `last_seen_ms` —— tick 是天然的节拍点
                #
                # 【为什么不放在观测线程里】
                # 观测线程每秒要处理几千条，每条都调 `maybe_flush()`
                # 会做无谓的时钟读取。tick 每秒一次，正好合适。
                self._flush_alerts()
            except Exception as exc:  # pragma: no cover
                logger.warning("tick 发布失败：%s", exc)

            sleep_for = next_at - time.monotonic()
            if sleep_for < 0:
                # 已经落后太多 —— 重新对齐，不要追着补发（会造成 tick 风暴）
                next_at = time.monotonic()
                sleep_for = interval
            self._stop.wait(sleep_for)

    # -- 状态 ---------------------------------------------------------------

    def current_state(self) -> Dict[str, Any]:
        """当前流状态 —— 供客户端重连恢复。"""
        with self._lock:
            source = self._source
        return {
            "stream_id": self.clock.stream_id,
            "dataset": self.clock.session.dataset,
            "time_ms": self.clock.current_time_ms(),
            "duration_ms": self.clock.session.duration_ms,
            "playing": self.clock.session.playing,
            "seq": self.publisher.current_seq(self.clock.stream_id),
            "observations_published": self._observations_published,
            "source_total": source.total if source else 0,
            "source_cursor": source.cursor if source else 0,
        }

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            source = self._source
        lat = self._latencies_ms
        return {
            "observations_published": self._observations_published,
            "ticks_published": self._ticks_published,
            "buffer": self.buffer.stats(),
            "publisher": self.publisher.stats(),
            "clock": self.clock.stats(),
            "source": {
                "total": source.total if source else 0,
                "cursor": source.cursor if source else 0,
                "speedup": source.speedup if source else 0,
            },
            "publish_latency_ms": {
                "last": round(lat[-1], 3) if lat else None,
                "avg": round(sum(lat) / len(lat), 3) if lat else None,
                "max": round(max(lat), 3) if lat else None,
                "samples": len(lat),
            },
        }


#: 全局单例
#:
#: 【为什么叫 `stream_manager` 而不是 `manager`】
#: 本模块名就叫 `manager.py`。若把实例也叫 `manager`，
#: `from .manager import manager` 会让 `stream.manager` 指向实例而非模块，
#: 子模块名被遮蔽。用不同的名字从根上避开。
stream_manager = StreamManager()
