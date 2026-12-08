# -*- coding: utf-8 -*-
"""
互联口拥塞 · 节拍排队演练引擎(无 Flask 依赖)

与 engine.SimEngine 的"动作即逐跳走完"模式并存, 本模块实现值班员视角的
**节拍排队**模型:

拓扑(与原演练相同)::

    HA ---- SW1 ========== SW2 ---- HB
    GW1 ---/   (拥塞方向)   \--- GW2

核心规则(对应演练要求):

1. 时间离散为"拍": 每调用一次 :meth:`CongestionEngine.step` 推进一拍;
   拍初先记录两类队列积压, 拍内最多从 SW2->SW1 互联口发送一帧。
2. 方向不对称: **SW2 发往 SW1**(SW2 p3 -> SW1 p3)的帧先进入排队队列;
   **SW1 -> SW2** 反向链路即时转发, 不排队、不占拍。
3. 队列按帧性质分两类: ``normal``(普通试发请求/网关应答) 与
   ``garp``(免费 ARP 跨链路副本)。同类严格按入队顺序(FIFO)发送。
4. 类间公平调度采用"最久未服务优先(LRU)": 任一拍两类都有积压时,
   优先发送距上次服务最久的那一类队首(首次按入队次序破平)。
   该策略保证: *若连续三拍在拍初两类都有积压, 这三拍内每类至少发出一帧*
   (任意一类至多被连续跳过一拍)。引擎在每拍记录滚动三拍窗口的校验结果。
5. 跨链路帧只有在被实际发出、到达 SW1 之后, 才由 SW1 学习源 MAC 并
   做目的查表; 排队期间对端 MAC 表不发生任何变化。
6. 请求到达网关后, 只有**当时的主网关** active 能以 vMAC 身份应答;
   切主不改 MAC 表、不清队列。
7. 每个请求编号给出三态终态:
   ``queued``(仍在排队/在途) / ``answered``(终端已收到应答) /
   ``no_answer``(最终无应答, 附具体原因)。

引擎本身不依赖 Flask, 可直接用 unittest 断言(见 tests/test_cong_engine.py)。
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from typing import Optional

from engine import (  # noqa: E402
    ALL_ENDPOINTS,
    GATEWAYS,
    LINKS,
    PEER,
    TERMINALS,
    VIRTUAL_MAC,
    Frame,
)

# ---- 队列类别 ----------------------------------------------------------------

CLS_NORMAL = "normal"
CLS_GARP = "garp"
CLASS_LABEL = {CLS_NORMAL: "普通帧", CLS_GARP: "免费 ARP"}
# 参与三拍公平约束的两个类别(普通帧 = 请求 + 应答)
FAIR_CLASSES = (CLS_NORMAL, CLS_GARP)

BROADCAST_MAC = "FF:FF:FF:FF:FF:FF"


# ---- 数据结构 ----------------------------------------------------------------

@dataclass
class QItem:
    """SW2->SW1 互联口排队队列中的一帧(跨链路副本)。"""
    qid: str                       # 队列项编号 Q1, Q2 ...
    cls: str                       # normal / garp
    frame: Frame                   # 被排队的帧
    role: str                      # request-cross / response-cross / garp-cross
    seq: Optional[int]            # 关联请求编号(GARP 为 None)
    enqueue_beat: int              # 入队时的拍号(已完成推进数; 初始为 0)
    enqueue_order: int             # 全局入队次序(同类 FIFO / 破平用)
    status: str = "queued"         # queued / sent
    send_beat: Optional[int] = None
    wait_beats: Optional[int] = None
    sent_order: Optional[int] = None   # 实际发帧顺序(从 1 开始)
    schedule_reason: str = ""
    arrival_hops: list = field(default_factory=list)  # 到达 SW1 后的逐跳记录
    effect: str = ""               # 到达后学习/转发的关键效果


@dataclass
class ReqState:
    """一个编号试发请求的端到端状态台账。"""
    seq: int
    terminal: str
    created_beat: int
    status: str = "queued"          # queued / answered / no_answer
    stage: str = "已生成, 处理中"
    answer_beat: Optional[int] = None
    answer_note: str = ""
    no_answer_reason: str = ""
    queue_qids: list = field(default_factory=list)
    timeline: list = field(default_factory=list)


@dataclass
class BeatRecord:
    """一拍的拍初积压、调度与公平校验留痕。"""
    beat: int
    start_backlog: dict
    idle: bool = False
    sent_qid: Optional[str] = None
    sent_cls: Optional[str] = None
    sent_seq: Optional[int] = None
    sent_kind: Optional[str] = None
    schedule_reason: str = ""
    window_ok: bool = True
    window_detail: str = ""


@dataclass
class CEvent:
    index: int
    beat: int
    kind: str
    text: str
    data: dict = field(default_factory=dict)


# ---- 引擎 --------------------------------------------------------------------

class CongestionEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self.reset()

    # ---------------- 初始化 / 快照 -------------------------------------------

    def reset(self) -> dict:
        """回到空状态: 拍号 0、空 MAC 表、空队列、GW1 为主。"""
        with self._lock:
            self.beat = 0
            self.active = "GW1"
            self.switched = False
            self.mac_tables = {"SW1": {}, "SW2": {}}

            self.q_normal: list[QItem] = []
            self.q_garp: list[QItem] = []
            self.items: list[QItem] = []          # 全部队列项(按入队次序)
            self.send_log: list[str] = []         # 实际发出的 qid 次序
            self.last_service_beat = {CLS_NORMAL: 0, CLS_GARP: 0}

            self.requests: dict[int, ReqState] = {}
            self.next_seq = 1
            self.next_q = 1
            self.enqueue_order = 0

            self.beats: list[BeatRecord] = []
            self.fairness_windows: list[dict] = []
            self.fairness_violations = 0

            self.events: list[CEvent] = []
            self.last_action_trace: list[dict] = []
            self.last_action_summary = "拥塞演练已从空状态就绪: SW2→SW1 互联口暂无积压"
            self.last_step: Optional[dict] = None
            self._log("拥塞演练初始化(空状态): 第 0 拍, GW1 为当前主, 两台交换机 MAC 表为空, "
                      "SW2→SW1 队列空; 每点一次'推进一拍'最多发送一帧", "info")
            return self.snapshot()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "mode": "congestion",
                "beat": self.beat,
                "active": self.active,
                "switched": self.switched,
                "virtual_mac": VIRTUAL_MAC,
                "mac_tables": copy.deepcopy(self.mac_tables),
                "queues": {
                    CLS_NORMAL: [self._item_dict(it) for it in self.q_normal],
                    CLS_GARP: [self._item_dict(it) for it in self.q_garp],
                },
                "queue_counts": {
                    CLS_NORMAL: len(self.q_normal),
                    CLS_GARP: len(self.q_garp),
                    "total": len(self.q_normal) + len(self.q_garp),
                },
                "send_order": [self._item_dict(self._q_by_id(qid))
                               for qid in self.send_log],
                "requests": [self._req_dict(self.requests[seq])
                             for seq in sorted(self.requests)],
                "beats": [self._beat_dict(b) for b in self.beats],
                "fairness_windows": list(self.fairness_windows[-12:]),
                "fairness_violations": self.fairness_violations,
                "events": [e.__dict__ for e in self.events[-80:]],
                "last_action_trace": self.last_action_trace,
                "last_step": self.last_step,
                "last_action_summary": self.last_action_summary,
                "links": LINKS,
                "terminals": TERMINALS,
                "gateways": GATEWAYS,
                "class_labels": CLASS_LABEL,
                "wait_rule": ("等待拍数 = 发出拍号 - 入队时拍号; 拍号从 1 起计推进, "
                              "动作发生在两拍之间时入队拍号取当前已完成拍数"),
            }

    # ---------------- 对外动作 ------------------------------------------------

    def send_request(self, terminal: str) -> dict:
        """从 HA/HB 发一个编号请求; 立即路径当场走完, 需跨拥塞链路的副本入队。"""
        with self._lock:
            if terminal not in TERMINALS:
                raise ValueError("未知终端: %s" % terminal)
            seq = self.next_seq
            self.next_seq += 1
            rs = ReqState(seq=seq, terminal=terminal, created_beat=self.beat,
                          stage="请求帧进入交换机处理")
            self.requests[seq] = rs

            frame = Frame(src=TERMINALS[terminal], dst=VIRTUAL_MAC,
                          kind="request", seq=seq,
                          note="%s 发出的 #%d 请求" % (terminal, seq))
            trace, delivered, enqueued = self._run_immediate(frame, origin=terminal)
            self.last_action_trace = trace

            self._handle_request_immediate(seq, rs, frame, delivered, enqueued, trace)

            self.last_action_summary = self._request_summary(seq, terminal, rs, enqueued)
            self._log(self.last_action_summary, "send",
                      data={"terminal": terminal, "seq": seq,
                            "enqueued": [q.qid for q in enqueued]})
            return self.snapshot()

    def switchover(self) -> dict:
        """积压中也可切主; 单向 GW1 -> GW2, 不碰队列与 MAC 表。"""
        with self._lock:
            if self.switched:
                self._log("主备已切换过, 重复切主被忽略(队列与表项均不变)", "warn")
                return self.snapshot()
            self.switched = True
            self.active = "GW2"
            n = len(self.q_normal) + len(self.q_garp)
            self.last_action_summary = (
                "已切主 GW1→GW2(当前主=GW2); 互联口仍有 %d 帧积压(普通 %d / 免费ARP %d), "
                "队列顺序与两台交换机 MAC 表均保持不变"
                % (n, len(self.q_normal), len(self.q_garp)))
            self._log("执行切主: GW1 降级, GW2 接管 vMAC; 此刻 SW2→SW1 队列积压 %d 帧; "
                      "切主不会清空队列、不会改 MAC 表——排队帧稍后到达 SW1 时, "
                      "只有 GW2 能应答(而队列方向先到 SW1 侧的 GW1)" % n,
                      "switchover", data={"backlog": n})
            self.last_action_trace = []
            return self.snapshot()

    def send_garp(self) -> dict:
        """当前主 GW2 发免费 ARP: SW2 立即学习, 跨 SW1 的广播副本进入拥塞队列。"""
        with self._lock:
            if not self.switched:
                self._log("尚未切主: 免费 ARP 由新主 GW2 在切主后发送, 本次操作忽略", "warn")
                return self.snapshot()
            garp = Frame(src=VIRTUAL_MAC, dst=BROADCAST_MAC, kind="garp",
                         note="新主 GW2 的免费 ARP 通告")
            trace, delivered, enqueued = self._run_immediate(garp, origin="GW2")
            self.last_action_trace = trace
            qids = [q.qid for q in enqueued]
            self.last_action_summary = (
                "GW2 发送免费 ARP: SW2 立即把 vMAC 学到 p1(经 GW2/新主); "
                "广播副本向 HB 的一份即时送达, 向 SW1 的一份%s进入 SW2→SW1 队列"
                % ("(%s)" % ",".join(qids) if qids else "未产生(链路状态异常)"))
            self._log("新主 GW2 发送免费 ARP, 跨链路副本入队 %s(类别=免费ARP, 同类 FIFO)"
                      % (",".join(qids) if qids else "无"),
                      "garp", data={"qids": qids})
            return self.snapshot()

    def load_scenario(self) -> dict:
        """
        一键载入"两类帧争用 + 积压中切主"自测剧本(从空状态重建):

        拍0: HA#1 经 GW1 即时获答(建立 SW1 旧路表项);
             HB#2 的请求副本入队 Q1, 推进 1 拍 -> Q1 发出并由 GW1 应答,
             HB 收到 #2 应答(普通帧排队 1 拍后成功);
        拍1: 连续 HB#3/#4/#5 三个普通请求(此时 SW2 的 vMAC 已指向 SW1 旧路,
             全部单播进拥塞队列 Q2-Q4);
             积压中切主 GW1→GW2;
             连发两份免费 ARP -> Q5/Q6(garp 类)入队;
        至此队列 = 普通×3 + 免费ARP×2, 请值班员逐拍推进 5 次,
        观察 LRU 公平发帧次序、等待拍数、三拍公平窗口与各请求终态。
        """
        with self._lock:
            self.reset()
            # 1) 两端之一 HA: 空表泛洪 -> GW1(当前主)即时应答, 建立 SW1 旧路
            self.send_request("HA")
            # 2) HB#2: SW2 尚不知道 vMAC -> 泛洪, p3 副本 Q1 入队
            self.send_request("HB")
            # 推进一拍: Q1 到达 SW1 -> 命中 GW1 旧路 -> GW1 应答, 反向即时回 HB
            self.step()
            # 此时 SW2 已从 GW1 应答学到 vMAC -> p3(SW1, old_master);
            # 后续 HB 请求在 SW2 被单播向 p3, 每个只产生一个排队副本
            self.send_request("HB")   # #3 -> Q2
            self.send_request("HB")   # #4 -> Q3
            self.send_request("HB")   # #5 -> Q4
            # 3) 积压中切主
            self.switchover()
            # 4) 两份免费 ARP 加入争用
            self.send_garp()         # Q5
            self.send_garp()         # Q6
            self.last_action_summary = (
                "自测剧本已就绪(拍 %d): 发帧顺序已记录 Q1=#2(排队1拍后获答); "
                "当前积压 普通×3(#3/#4/#5=Q2-Q4) + 免费ARP×2(Q5-Q6), 当前主=GW2; "
                "请点击'推进一拍' 5 次, 预期发送次序 Q5→Q2→Q6→Q3→Q4"
                % self.beat)
            self._log("一键自测剧本载入完成: 空状态重建, 覆盖两端试发、排队获答、"
                      "积压中切主、普通帧与免费 ARP 争用; 等待逐拍验证", "scenario")
            return self.snapshot()

    # ---------------- 节拍推进(核心) -----------------------------------------

    def step(self) -> dict:
        """推进一拍: 拍初记积压 -> 公平选一类队首 -> 发送一帧 -> 实际到达 SW1 处理。"""
        with self._lock:
            self.beat += 1
            b = self.beat
            start_backlog = {CLS_NORMAL: len(self.q_normal),
                             CLS_GARP: len(self.q_garp)}
            rec = BeatRecord(beat=b, start_backlog=start_backlog)

            total = start_backlog[CLS_NORMAL] + start_backlog[CLS_GARP]
            if total == 0:
                rec.idle = True
                rec.window_ok, rec.window_detail = self._fairness_verdict(b, rec)
                self.beats.append(rec)
                self._log("第 %d 拍: 拍初两类队列均无积压, 本拍空转(不发送帧)" % b,
                          "beat-idle")
                self.last_step = {"beat": b, "idle": True,
                                  "start_backlog": start_backlog}
                return self.snapshot()

            item, cls, reason = self._schedule(b, start_backlog)
            item.status = "sent"
            item.send_beat = b
            item.wait_beats = b - item.enqueue_beat
            item.sent_order = len(self.send_log) + 1
            item.schedule_reason = reason
            self.send_log.append(item.qid)
            self.last_service_beat[cls] = b

            rec.sent_qid = item.qid
            rec.sent_cls = cls
            rec.sent_seq = item.seq
            rec.sent_kind = item.frame.kind
            rec.schedule_reason = reason

            # 帧跨过互联链路, **此刻才实际到达 SW1** 并被学习/查表
            arrival_hops, deliveries = self._arrive_at_sw1(item)
            item.arrival_hops = arrival_hops
            item.effect = self._effect_text(item, arrival_hops, deliveries)

            extra_trace = self._resolve_arrival(item, arrival_hops, deliveries, b)

            rec.window_ok, rec.window_detail = self._fairness_verdict(b, rec)
            self.beats.append(rec)

            self.last_step = {
                "beat": b, "idle": False,
                "qid": item.qid, "cls": cls,
                "cls_label": CLASS_LABEL[cls],
                "kind": item.frame.kind, "seq": item.seq,
                "sent_order": item.sent_order,
                "wait_beats": item.wait_beats,
                "enqueue_beat": item.enqueue_beat,
                "schedule_reason": reason,
                "hops": arrival_hops,
                "response_hops": extra_trace,
                "effect": item.effect,
                "start_backlog": start_backlog,
                "window_detail": rec.window_detail,
                "window_ok": rec.window_ok,
            }
            self.last_action_trace = arrival_hops + extra_trace
            self.last_action_summary = (
                "第 %d 拍发出第 %d 帧: %s(%s%s), 入队拍 %d → 发出拍 %d, 等待 %d 拍"
                % (b, item.sent_order, item.qid, CLASS_LABEL[cls],
                   (" #%d" % item.seq) if item.seq is not None else "",
                   item.enqueue_beat, b, item.wait_beats))
            self._log(self.last_action_summary + " | " + item.effect, "beat-send",
                      data={"beat": b, "qid": item.qid, "cls": cls,
                            "seq": item.seq, "wait": item.wait_beats,
                            "order": item.sent_order})
            return self.snapshot()

    # ---------------- 调度 -----------------------------------------------------

    def _schedule(self, beat: int, start_backlog: dict) -> tuple[QItem, str, str]:
        """
        拍内选帧: 同类 FIFO; 两类都积压时按"最久未服务类优先"(LRU)。

        破平: 两类上次服务拍号相同(通常是开局第 1 拍)时, 选队首入队次序更早的类。
        """
        backlogged = [c for c in FAIR_CLASSES if start_backlog[c] > 0]
        if len(backlogged) == 1:
            cls = backlogged[0]
            item = getattr(self, "q_%s" % cls).pop(0)
            reason = ("拍初仅【%s】有积压(%d 帧), 发送该类队首; 同类按入队顺序(FIFO)"
                      % (CLASS_LABEL[cls], start_backlog[cls]))
            return item, cls, reason

        cls = min(
            backlogged,
            key=lambda c: (self.last_service_beat[c],
                            getattr(self, "q_%s" % c)[0].enqueue_order),
        )
        other = next(c for c in backlogged if c != cls)
        item = getattr(self, "q_%s" % cls).pop(0)
        reason = (
            "拍初积压 普通%d / 免费ARP%d(两类连续争用): 按类公平调度, "
            "【%s】最久未获服务(上次服务拍 %s)→ 发其队首 %s; 同类严格 FIFO。"
            "该规则保证连续三拍拍初双积压的窗口内两类各至少发出一帧"
            % (start_backlog[CLS_NORMAL], start_backlog[CLS_GARP],
               CLASS_LABEL[cls],
               ("无(第1拍)" if self.last_service_beat[cls] == 0
                else "第%d拍" % self.last_service_beat[cls]),
               item.qid))
        return item, cls, reason

    def _fairness_verdict(self, beat: int, rec: BeatRecord) -> tuple[bool, str]:
        """
        检查截至本拍的最近一个滚动三拍窗口:
        若三拍拍初两类均有积压, 窗口内两类都必须至少发出一帧。
        """
        # rec 尚未加入 self.beats, 故最近三拍 = 上两拍 + 本拍
        recent = (self.beats[-2:] + [rec])
        if len(recent) < 3:
            return True, "拍数不足 3, 三拍公平窗口尚未形成"
        starts = [r.start_backlog for r in recent]
        both_all = all(s[CLS_NORMAL] > 0 and s[CLS_GARP] > 0 for s in starts)
        sent_classes = [r.sent_cls for r in recent if r.sent_cls]
        beats = [r.beat for r in recent]
        if not both_all:
            detail = ("窗口第 %s 拍: 拍初未同时具备两类积压(普通%s/ARP%s), "
                      "三拍公平条款的前提不成立"
                      % ("-".join(map(str, beats)),
                         [s[CLS_NORMAL] for s in starts],
                         [s[CLS_GARP] for s in starts]))
            return True, detail
        ok = (CLS_NORMAL in sent_classes and CLS_GARP in sent_classes)
        sent_desc = []
        for r in recent:
            sent_desc.append("第%d拍→%s" % (r.beat,
                             CLASS_LABEL[r.sent_cls] if r.sent_cls else "空转"))
        detail = ("窗口第 %s 拍拍初两类均有积压; 窗口发送: %s; 两类各至少一帧 → %s"
                  % ("-".join(map(str, beats)), "、".join(sent_desc),
                     "满足公平约束 ✔" if ok else "违反公平约束 ✘"))
        verdict = {"beats": beats, "start_backlog": starts,
                   "sent_classes": sent_classes, "ok": ok, "detail": detail}
        self.fairness_windows.append(verdict)
        if not ok:
            self.fairness_violations += 1
        return ok, detail

    # ---------------- 帧的即时传送(非拥塞边) ---------------------------------

    def _run_immediate(self, frame: Frame, origin: str):
        """
        从端点 origin 发出帧, 沿拓扑即时推进; 遇到 SW2->SW1 拥塞边时
        不穿越, 改为入队等待节拍。返回 (逐跳 dict 列表, 实际收到帧的端点集合,
        本次新入队的 QItem 列表)。
        """
        trace: list[dict] = []
        delivered: set[str] = set()
        enqueued: list[QItem] = []

        first_sw = self._switch_of(origin)
        first_port = LINKS[first_sw][origin]
        first_directed = (first_sw, first_port)
        bfs: list[tuple[str, int, Frame, set]] = [
            (first_sw, first_port, frame, {first_directed})]
        max_hops = 8

        while bfs and len(trace) < max_hops:
            sw, in_port, fr, used = bfs.pop(0)
            hop = self._switch_process(sw, in_port, fr)
            trace.append(hop)
            for out_port in hop["out_ports"]:
                peer = PEER[sw][out_port]
                if peer in ALL_ENDPOINTS:
                    if self._endpoint_accepts(peer, fr):
                        delivered.add(peer)
                    continue
                # 对端是交换机
                if sw == "SW2" and peer == "SW1":
                    # 唯一拥塞方向: SW2 p3 -> SW1 p3, 帧先排队
                    item = self._enqueue(fr)
                    hop["queued_qid"] = item.qid
                    enqueued.append(item)
                    continue
                # 反向 SW1 -> SW2: 即时转发
                peer_in = LINKS[peer][sw]
                directed = (peer, peer_in)
                if directed in used:
                    continue
                bfs.append((peer, peer_in, fr, used | {directed}))

        return trace, delivered, enqueued

    def _arrive_at_sw1(self, item: QItem) -> tuple[list[dict], set[str]]:
        """排队帧被发出后, 实际到达 SW1 端口 3, 执行学习+查表并投递到直连端点。"""
        hop = self._switch_process("SW1", 3, item.frame)
        hops = [hop]
        delivered: set[str] = set()
        for out_port in hop["out_ports"]:
            peer = PEER["SW1"][out_port]
            if peer in ALL_ENDPOINTS and self._endpoint_accepts(peer, item.frame):
                delivered.add(peer)
        return hops, delivered

    def _resolve_arrival(self, item: QItem, hops: list[dict],
                          deliveries: set[str], beat: int) -> list[dict]:
        """排队帧到达 SW1 后的业务语义: 网关应答 / 终端收帧 / 请求终态落账。"""
        extra: list[dict] = []

        if item.cls == CLS_GARP:
            # GARP 只改变学习结果, 无请求编号、无应答
            return extra

        rs = self.requests.get(item.seq) if item.seq is not None else None

        if item.role == "response-cross":
            # GW2 对某请求的应答帧排队后到达 SW1, 应转发给 SW1 侧终端(HA)
            if rs is None:
                return extra
            dst_terminal = rs.terminal
            if dst_terminal in deliveries:
                self._mark_answered(
                    rs, beat,
                    "主网关 %s 的应答经 SW2→SW1 排队链路于第 %d 拍实际到达 %s"
                    % (self.active, beat, dst_terminal))
            elif not hops[0]["dropped"]:
                # 泛洪兜底也应到达; 理论上不会走到
                self._mark_answered(rs, beat,
                                     "应答于第 %d 拍经 SW1 泛洪送达 %s"
                                     % (beat, dst_terminal))
            else:
                self._mark_no_answer(
                    rs, "应答帧 %s 到达 SW1 时查目的 %s 命中入端口 p3, 被防环丢弃"
                        % (item.qid, item.frame.dst), beat)
            return extra

        # role == request-cross: 编号请求的跨链路副本到达 SW1
        if rs is None:
            # 白盒/异常构造的无编号帧: 逐跳效果已记录, 无请求台账可落账
            return extra
        if rs.status == "answered":
            rs.timeline.append("第%d拍: 排队副本 %s 到达 SW1(原请求已由其他路径获答, 终态不变)"
                               % (beat, item.qid))
            return extra

        hop0 = hops[0]
        gw_hits = [g for g in GATEWAYS if g in deliveries and g == "GW1"]
        if hop0["dropped"]:
            self._mark_no_answer(
                rs,
                "排队请求于第 %d 拍到达 SW1: 目的 vMAC 表项指向端口3(正是入端口, "
                "通常因免费 ARP 已把 SW1 学到 SW2/新主侧), 按防环规则丢弃, 未到达网关"
                % beat, beat)
            return extra

        if "GW1" in gw_hits:
            if self.active == "GW1":
                # 当时主仍是 GW1(切主前入队、切主前就被拍出): 生成应答并反向即时返回
                resp = Frame(src=VIRTUAL_MAC, dst=TERMINALS[rs.terminal],
                             kind="response", seq=rs.seq,
                             provenance="old_master",
                             note="GW1(当前主) 对 #%d 的排队请求应答" % rs.seq)
                rtrace, rdelivered, renq = self._run_immediate(resp, origin="GW1")
                extra.extend(rtrace)
                # 回程应答若产生排队项, 已由 _enqueue 按 seq 自动关联
                if rs.terminal in rdelivered:
                    self._mark_answered(
                        rs, beat,
                        "请求 #%d 的排队副本 %s 于第 %d 拍到达 SW1 并送达当前主 GW1; "
                        "GW1 应答沿 SW1→SW2 反向链路即时转发, %s 当拍收到"
                        % (rs.seq, item.qid, beat, rs.terminal))
                else:
                    self._mark_no_answer(
                        rs, "GW1 已应答但反向回程未送达 %s" % rs.terminal, beat)
            else:
                self._mark_no_answer(
                    rs,
                    "排队请求于第 %d 拍才跨链路到达 SW1 侧的 GW1; 积压期间已切主, "
                    "当前主为 GW2, 降级的 GW1 即使收到 vMAC 请求也不应答"
                    % beat, beat)
            return extra

        # 未丢弃但也没到网关(理论上 GARP/请求都会到 GW1 或被丢)
        self._mark_no_answer(
            rs, "排队请求 %s 第 %d 拍到达 SW1 后未送达任何网关(转发出口 %s)"
                % (item.qid, beat, hop0["out_ports"]), beat)
        return extra

    def _handle_request_immediate(self, seq, rs: ReqState, frame: Frame,
                                  delivered: set[str], enqueued: list[QItem],
                                  trace: list[dict]) -> None:
        """send_request 当场处理即时路径上的网关应答与终端收帧。"""
        rs.timeline.append("第%d拍边界: %s 发出 #%d, SW2/SW1 即时处理完成"
                           % (self.beat, rs.terminal, seq))
        if enqueued:
            qdesc = ",".join("%s(%s)" % (q.qid, CLASS_LABEL[q.cls]) for q in enqueued)
            rs.stage = ("请求帧在 SW2→SW1 队列中等待"
                        if all(q.role == "request-cross" for q in enqueued)
                        else "部分帧进入拥塞队列: " + qdesc)
            rs.timeline.append("跨链路副本入队: %s(入队拍 %d)" % (qdesc, self.beat))

        active_got = self.active in delivered
        gw_received = sorted(g for g in delivered if g in GATEWAYS)
        if gw_received:
            rs.timeline.append("即时送达网关: %s; 当前主=%s"
                                % (",".join(gw_received), self.active))

        if active_got:
            # 当前主当场收到请求 -> 生成应答并即时传送
            provenance = "old_master" if self.active == "GW1" else "new_master"
            resp = Frame(src=VIRTUAL_MAC, dst=TERMINALS[rs.terminal],
                         kind="response", seq=seq, provenance=provenance,
                         note="%s 对 #%d 的应答" % (self.active, seq))
            rtrace, rdelivered, renq = self._run_immediate(resp, origin=self.active)
            trace.extend(rtrace)
            if renq:
                # 排队项已在 _enqueue 中按 frame.seq 自动关联到本请求
                rs.stage = "主网关已应答, 应答帧在 SW2→SW1 队列中等待终端接收"
                rs.timeline.append("应答帧跨链路副本入队: %s"
                                   % ",".join(q.qid for q in renq))
            if rs.terminal in rdelivered:
                self._mark_answered(
                    rs, self.beat,
                    "当前主 %s 在动作当拍即收到 #%d 并应答, 反向/本地路径即时送达 %s"
                    % (self.active, seq, rs.terminal))
            elif not renq:
                self._mark_no_answer(rs, "主网关已应答但帧未能到达 %s" % rs.terminal,
                                     self.beat)
            # 若应答入队(renq 非空)且终端尚未收到: 保持 queued, 等 step 到达后落账
            return

        # 当前主没有在即时路径上收到请求
        if enqueued:
            # 还有跨链路排队副本未到达 -> 终态待定, 保持 queued
            if rs.status == "queued":
                rs.stage = "请求帧在 SW2→SW1 队列中等待(当前主尚未经队列收到)"
            return

        # 既无即时主网关应答, 也没有排队副本 -> 最终无应答(如切主后旧表把请求
        # 直接导向已降级 GW1, 帧全程不经过拥塞队列)
        if gw_received:
            reason = ("请求即时到达 %s, 但当前主是 %s, 非主网关不应答; "
                      "且无跨链路排队副本" % (",".join(gw_received), self.active))
        else:
            reason = "请求在即时转发中被交换机丢弃, 未到达任何网关"
        self._mark_no_answer(rs, reason, self.beat)

    # ---------------- MAC 学习 / 查表(与原演练同规则) ---------------------------

    def _switch_process(self, switch: str, in_port: int, frame: Frame) -> dict:
        """一台交换机对一帧的处理: 先学源 MAC(记录改路), 再查目的 MAC。"""
        table = self.mac_tables[switch]
        learned = None
        flipped = False

        if frame.src != BROADCAST_MAC:
            via = PEER[switch][in_port]
            origin = self._origin_label(frame, via)
            entry = {"mac": frame.src, "port": in_port, "via": via,
                     "origin": origin, "age": 0}
            old = table.get(frame.src)
            table[frame.src] = entry
            learned = entry
            flipped = old is not None and old["port"] != in_port
            learn_txt = "学习 %s → 端口%d(经 %s)%s" % (
                frame.src, in_port, via, "【表项被改路!】" if flipped else "")
        else:
            learn_txt = "广播源地址, 不学习"

        if frame.dst == BROADCAST_MAC:
            flooded = True
            out_ports = [p for p in LINKS[switch].values() if p != in_port]
            hit = None
            dropped = False
            lookup_txt = "广播帧, 向其余所有端口泛洪(出端口 %s)" % out_ports
        else:
            entry = table.get(frame.dst)
            if entry is None:
                flooded = True
                out_ports = [p for p in LINKS[switch].values() if p != in_port]
                hit = None
                dropped = False
                lookup_txt = "目的 %s 未知, 泛洪(出端口 %s)" % (frame.dst, out_ports)
            elif entry["port"] == in_port:
                flooded = False
                out_ports = []
                hit = entry["port"]
                dropped = True
                lookup_txt = ("目的 %s 命中端口%d, 但该端口正是入端口, "
                              "按防环规则丢弃(不回送)" % (frame.dst, entry["port"]))
            else:
                flooded = False
                hit = entry["port"]
                out_ports = [entry["port"]]
                dropped = False
                lookup_txt = "目的 %s 命中端口%d(经 %s), 单播转发" % (
                    frame.dst, entry["port"], entry["via"])

        return {
            "switch": switch, "in_port": in_port, "learned": learned,
            "flipped": flipped, "lookup_mac": frame.dst, "hit": hit,
            "flooded": flooded, "out_ports": out_ports, "dropped": dropped,
            "detail": "%s; %s" % (learn_txt, lookup_txt),
        }

    # ---------------- 终态落账 / 文案 ------------------------------------------

    def _mark_answered(self, rs: ReqState, beat: int, note: str) -> None:
        rs.status = "answered"
        rs.stage = "终端已收到应答"
        rs.answer_beat = beat
        rs.answer_note = note
        rs.timeline.append("第%d拍: ✔ %s" % (beat, note))
        self._log("请求 #%d(%s) 终态=终端已收到应答: %s" % (rs.seq, rs.terminal, note),
                  "answered", data={"seq": rs.seq, "beat": beat})

    def _mark_no_answer(self, rs: ReqState, reason: str, beat: int) -> None:
        if rs.status == "answered":
            return
        rs.status = "no_answer"
        rs.stage = "最终无应答"
        rs.no_answer_reason = reason
        rs.timeline.append("第%d拍: ✘ %s" % (beat, reason))
        self._log("请求 #%d(%s) 终态=最终无应答: %s" % (rs.seq, rs.terminal, reason),
                  "no-answer", data={"seq": rs.seq, "beat": beat})

    def _effect_text(self, item: QItem, hops: list[dict], deliveries: set[str]) -> str:
        h = hops[0]
        parts = [h["detail"]]
        if item.cls == CLS_GARP and h.get("flipped"):
            parts.append("★ 免费 ARP 实际到达后, SW1 的 vMAC 表项改路到 SW2/新主侧")
        if h["dropped"]:
            parts.append("该帧被 SW1 防环丢弃")
        eps = sorted(deliveries)
        if eps:
            parts.append("送达端点: %s" % ",".join(eps))
        return "；".join(parts)

    def _request_summary(self, seq: int, terminal: str, rs: ReqState,
                         enqueued: list[QItem]) -> str:
        base = "终端 %s 试发请求 #%d" % (terminal, seq)
        if rs.status == "answered":
            return base + "; " + rs.answer_note
        if rs.status == "no_answer":
            return base + "; 最终无应答: " + rs.no_answer_reason
        if enqueued:
            return base + "; 跨链路副本 %s 已入 SW2→SW1 队列(拍 %d), 等待逐拍发送" % (
                ",".join(q.qid for q in enqueued), self.beat)
        return base + "; " + rs.stage

    # ---------------- 辅助 -----------------------------------------------------

    def _enqueue(self, frame: Frame) -> QItem:
        self.enqueue_order += 1
        qid = "Q%d" % self.next_q
        self.next_q += 1
        cls = CLS_GARP if frame.kind == "garp" else CLS_NORMAL
        role = {
            "garp": "garp-cross",
            "request": "request-cross",
            "response": "response-cross",
        }.get(frame.kind, "normal-cross")
        item = QItem(qid=qid, cls=cls, frame=frame, role=role, seq=frame.seq,
                     enqueue_beat=self.beat, enqueue_order=self.enqueue_order)
        getattr(self, "q_%s" % cls).append(item)
        self.items.append(item)
        if frame.seq is not None and frame.seq in self.requests:
            self.requests[frame.seq].queue_qids.append(qid)
        return item

    def _q_by_id(self, qid: str) -> Optional[QItem]:
        for it in self.items:
            if it.qid == qid:
                return it
        return None

    @staticmethod
    def _switch_of(endpoint: str) -> str:
        for sw, ports in LINKS.items():
            if endpoint in ports:
                return sw
        raise ValueError("端点 %s 不在拓扑中" % endpoint)

    @staticmethod
    def _endpoint_accepts(endpoint: str, frame: Frame) -> bool:
        if endpoint in TERMINALS:
            return frame.dst in (TERMINALS[endpoint], BROADCAST_MAC)
        return frame.dst in (VIRTUAL_MAC, BROADCAST_MAC, GATEWAYS[endpoint])

    def _origin_label(self, frame: Frame, via: str) -> str:
        if frame.src == VIRTUAL_MAC:
            if frame.kind == "garp":
                return "new_master"
            return frame.provenance or ("old_master" if not self.switched else "new_master")
        return "terminal"

    def _log(self, text: str, kind: str, data: Optional[dict] = None) -> None:
        self.events.append(CEvent(len(self.events), self.beat, kind, text, data or {}))

    # ---------------- 序列化 ---------------------------------------------------

    def _item_dict(self, it: QItem) -> dict:
        f = it.frame
        return {
            "qid": it.qid,
            "cls": it.cls,
            "cls_label": CLASS_LABEL[it.cls],
            "role": it.role,
            "kind": f.kind,
            "kind_label": {"request": "普通试发请求", "response": "网关应答",
                            "garp": "免费 ARP"}.get(f.kind, f.kind),
            "seq": it.seq,
            "src": f.src,
            "dst": f.dst,
            "dst_name": self._name_of(f.dst),
            "enqueue_beat": it.enqueue_beat,
            "enqueue_order": it.enqueue_order,
            "status": it.status,
            "send_beat": it.send_beat,
            "wait_beats": it.wait_beats,
            "sent_order": it.sent_order,
            "schedule_reason": it.schedule_reason,
            "effect": it.effect,
            "arrival_hops": it.arrival_hops,
        }

    def _req_dict(self, rs: ReqState) -> dict:
        return {
            "seq": rs.seq,
            "terminal": rs.terminal,
            "terminal_mac": TERMINALS[rs.terminal],
            "created_beat": rs.created_beat,
            "status": rs.status,
            "status_label": {"queued": "仍在排队/在途", "answered": "终端已收到应答",
                              "no_answer": "最终无应答"}[rs.status],
            "stage": rs.stage,
            "answer_beat": rs.answer_beat,
            "answer_note": rs.answer_note,
            "no_answer_reason": rs.no_answer_reason,
            "queue_qids": list(rs.queue_qids),
            "timeline": list(rs.timeline),
        }

    @staticmethod
    def _beat_dict(b: BeatRecord) -> dict:
        return {
            "beat": b.beat,
            "start_backlog": b.start_backlog,
            "idle": b.idle,
            "sent_qid": b.sent_qid,
            "sent_cls": b.sent_cls,
            "sent_cls_label": CLASS_LABEL.get(b.sent_cls) if b.sent_cls else None,
            "sent_seq": b.sent_seq,
            "sent_kind": b.sent_kind,
            "schedule_reason": b.schedule_reason,
            "window_ok": b.window_ok,
            "window_detail": b.window_detail,
        }

    @staticmethod
    def _name_of(mac: str) -> str:
        for name, m in ALL_ENDPOINTS.items():
            if m == mac:
                return name
        if mac == VIRTUAL_MAC:
            return "vMAC"
        if mac == BROADCAST_MAC:
            return "广播"
        return mac


# ---- 全局单例 + 锁 -----------------------------------------------------------

_cong_engine: Optional[CongestionEngine] = None
_cong_lock = threading.Lock()


def get_cong_engine() -> CongestionEngine:
    global _cong_engine
    if _cong_engine is None:
        with _cong_lock:
            if _cong_engine is None:
                _cong_engine = CongestionEngine()
    return _cong_engine
