# -*- coding: utf-8 -*-
"""
VRRP 式主备网关切换 + 二层交换机 MAC 学习 演练引擎

拓扑:
    HA ---- SW1 ========== SW2 ---- HB
    GW1 ---/                \--- GW2

- GW1/GW2 共享虚拟 MAC(VRRP vMAC), 任一时刻只有"当前主"能以 vMAC 身份应答。
- 两台交换机对每个入帧执行: 先按 源 MAC 学习入端口, 再按目的 MAC 查表;
  表项命中 -> 单播转发; 未命中 -> 向其余端口泛洪。
- 切换前暂扣一份原主(GW1)生成的应答; 切换后可以放行(迟发)或丢弃。
- 恢复条件: 两台交换机的 vMAC 表项都指向新主 GW2 一侧,
  且迟发的旧应答不会再把任何表项改回旧路(暂扣队列为空), 才算恢复。

引擎本身不依赖 Flask, 方便用 pytest/原生 unittest 做断言测试。
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from typing import Optional

# ---- 常量: 节点 / 地址 / 链路 -------------------------------------------------

VIRTUAL_MAC = "00:00:5E:00:01:01"   # VRRP 虚拟 MAC
GW1_MAC = "02:00:00:00:00:01"
GW2_MAC = "02:00:00:00:00:02"
HA_MAC = "02:00:00:00:00:0A"
HB_MAC = "02:00:00:00:00:0B"

# 交换机端口: (对端节点名 -> 端口号)
LINKS = {
    "SW1": {"HA": 1, "GW1": 2, "SW2": 3},
    "SW2": {"GW2": 1, "HB": 2, "SW1": 3},
}
# 反查表: 交换机某端口连的是谁
PEER = {
    sw: {port: peer for peer, port in ports.items()}
    for sw, ports in LINKS.items()
}
TERMINALS = {"HA": HA_MAC, "HB": HB_MAC}
GATEWAYS = {"GW1": GW1_MAC, "GW2": GW2_MAC}
ALL_ENDPOINTS = {**TERMINALS, **GATEWAYS}


# ---- 数据结构 ----------------------------------------------------------------

@dataclass
class Frame:
    """一帧以太网报文。"""
    src: str
    dst: str
    kind: str                 # request / response / garp
    seq: Optional[int] = None  # 请求编号; garp 为 None
    note: str = ""            # 页面上的补充说明
    provenance: str = ""      # response 专用: old_master / new_master
    held_id: Optional[int] = None  # 迟发应答在暂扣队列中的 id


@dataclass
class Hop:
    """帧在一台交换机上的一次处理记录(供页面展示路径)。"""
    switch: str
    in_port: Optional[int]      # None 表示该帧由本交换机直连端点发出
    learned: Optional[dict]     # 本次学习写入/刷新的表项
    lookup_mac: str
    hit: Optional[int]          # 查表命中的端口; None=未命中
    flooded: bool
    out_ports: list             # 实际发出的端口
    dropped: bool = False       # 命中端口 == 入端口 -> 丢弃(不回送)
    detail: str = ""


@dataclass
class HeldPacket:
    """被暂扣的旧主应答。"""
    held_id: int
    frame: Frame
    created_at: int             # 事件序号
    reason: str


@dataclass
class Event:
    """全局事件流中的一条(页面时间线 + 恢复判定留痕)。"""
    index: int
    text: str
    kind: str                   # info / send / hold / switchover / release / drop / garp / age / recover / warn
    data: dict = field(default_factory=dict)


# ---- 引擎本体 ----------------------------------------------------------------

class SimEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self.reset()

    # ---------------- 初始化 / 快照 ----------------

    def reset(self):
        with self._lock:
            self.active = "GW1"                 # 当前主网关
            self.switched = False               # 是否发生过主备切换
            self.mac_tables = {"SW1": {}, "SW2": {}}
            # 表项结构: {mac: {"port": int, "via": 端点名, "origin": old_master/new_master/terminal, "age": int}}
            self.held: list[HeldPacket] = []
            self.next_held_id = 1
            self.next_seq = 1
            self.events: list[Event] = []
            self.last_trace: list[dict] = []    # 最近一次动作的逐跳路径
            self.last_action_summary = ""
            self._recover_logged = False        # 防止"已恢复"事件重复刷时间线
            self._log("初始化: GW1 为当前主网关, 两台交换机 MAC 表为空", "info")
            return self.snapshot()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "active": self.active,
                "switched": self.switched,
                "virtual_mac": VIRTUAL_MAC,
                "mac_tables": copy.deepcopy(self.mac_tables),
                "held": [
                    {"held_id": h.held_id, "seq": h.frame.seq,
                     "src": h.frame.src, "dst": h.frame.dst,
                     "dst_name": self._name_of(h.frame.dst),
                     "created_at": h.created_at, "reason": h.reason}
                    for h in self.held
                ],
                "next_seq": self.next_seq,
                "events": [e.__dict__ for e in self.events[-60:]],
                "last_trace": self.last_trace,
                "last_action_summary": self.last_action_summary,
                "recovery": self._recovery_status(),
                "links": LINKS,
                "terminals": TERMINALS,
                "gateways": GATEWAYS,
            }

    # ---------------- 对外动作 ----------------

    def send_request(self, terminal: str, hold_response: bool) -> dict:
        """从指定终端发一个编号请求。应答由当前主生成; 可选择暂扣原主应答。"""
        with self._lock:
            if terminal not in TERMINALS:
                raise ValueError("未知终端: %s" % terminal)
            seq = self.next_seq
            self.next_seq += 1
            req = Frame(src=TERMINALS[terminal], dst=VIRTUAL_MAC,
                        kind="request", seq=seq,
                        note="%s 发出的 #%d 请求" % (terminal, seq))
            trace, delivered_to = self._transport(req, origin=terminal)
            self.last_trace = trace
            summary = "终端 %s 试发请求 #%d" % (terminal, seq)

            resp_frame = None
            if delivered_to:
                # 泛洪时两台网关都可能收到帧(同一广播域行为),
                # 但只有"当前主"能以虚拟 MAC 身份生成应答。
                gw_received = delivered_to if isinstance(delivered_to, list) else [delivered_to]
                active_got_it = self.active in gw_received
                if active_got_it:
                    resp_frame = Frame(
                        src=VIRTUAL_MAC, dst=TERMINALS[terminal],
                        kind="response", seq=seq,
                        provenance=("old_master" if not self.switched else "new_master"),
                        note=("%s 生成的 #%d 应答"
                              % ("原主 GW1" if not self.switched else "新主 GW2", seq)))
                    self._log("%s 收到请求 #%d 并生成应答(同域另一台网关即使收到也不应答)",
                              "info", text_args=(self.active, seq))
                else:
                    # 帧只到达了非主网关(旧主), 它不能应答
                    self._log("请求 #%d 仅到达 %s, 当前主 %s 未收到, 无应答产生",
                              "warn", text_args=(seq, ",".join(gw_received), self.active))
            else:
                self._log("请求 #%d 未能到达任何网关(中途被交换机丢弃)", "warn",
                          text_args=(seq,))

            if resp_frame is not None:
                # 切换前 + 勾选暂扣 -> 进暂扣队列
                if hold_response and not self.switched and resp_frame.provenance == "old_master":
                    hid = self.next_held_id
                    self.next_held_id += 1
                    hp = HeldPacket(hid, resp_frame, len(self.events),
                                    reason="手动暂扣: 留待切换后迟发")
                    self.held.append(hp)
                    trace.append({
                        "switch": None, "in_port": None, "learned": None,
                        "lookup_mac": resp_frame.dst, "hit": None,
                        "flooded": False, "out_ports": [], "dropped": False,
                        "detail": "应答 #%d 已生成但被暂扣(held_id=%d), 未进入链路" % (seq, hid),
                    })
                    self._log("原主 GW1 对 #%d 的应答被暂扣(held_id=%d)", "hold",
                              text_args=(seq, hid), data={"held_id": hid, "seq": seq})
                    summary += "; 应答已暂扣"
                else:
                    sub_trace, _ = self._transport(resp_frame, origin=self.active)
                    trace.extend(sub_trace)
                    summary += "; %s应答已沿原路返回" % (
                        "旧主" if resp_frame.provenance == "old_master" else "新主")
            else:
                summary += "; 无应答产生"

            self.last_action_summary = summary
            self._log(summary, "send", data={"terminal": terminal, "seq": seq})
            self._check_recovery()
            return self.snapshot()

    def switchover(self) -> dict:
        """执行一次主备切换 GW1 -> GW2(只允许单向切换一次)。"""
        with self._lock:
            if self.switched:
                self._log("主备已切换过, 重复操作被忽略", "warn")
                return self.snapshot()
            self.switched = True
            self.active = "GW2"
            # 关键: 切换不会自动刷新交换机 MAC 表, 旧表项原样保留
            self._log("执行主备切换: GW1 降级, GW2 接管虚拟 MAC %s; 两台交换机 MAC 表保持不变(旧表项仍指向 GW1 侧)",
                      "switchover", text_args=(VIRTUAL_MAC,))
            self.last_action_summary = "已切主: 当前主=GW2, 但交换机尚未学到新路"
            self.last_trace = []
            self._check_recovery()
            return self.snapshot()

    def release_held(self, held_id: int) -> dict:
        """放行一份暂扣的旧主应答(迟发应答), 观察它对 MAC 表的影响。"""
        with self._lock:
            hp = self._take_held(held_id)
            if hp is None:
                return self.snapshot()
            f = hp.frame
            f.held_id = held_id
            self._log("放行迟发的旧主应答 #%d(held_id=%d), 源 MAC 仍为虚拟 MAC",
                      "release", text_args=(f.seq, held_id),
                      data={"held_id": held_id, "seq": f.seq})
            trace, delivered_to = self._transport(f, origin="GW1")
            for hop in trace:
                if hop.get("learned") and hop["learned"].get("mac") == VIRTUAL_MAC:
                    hop["detail"] += "  ⚠ 旧应答把该交换机的 vMAC 表项重新学回旧路!"
            self.last_trace = trace
            dst_name = self._name_of(f.dst)
            delivered_set = delivered_to if isinstance(delivered_to, list) else [delivered_to]
            if dst_name in TERMINALS and dst_name in delivered_set:
                ending = "旧应答最终送达 %s, 但沿途已把 vMAC 表项学回旧路" % dst_name
            else:
                ending = "旧应答未能送达目的终端(被改回旧路的表项导向已降级的 GW1 一侧)"
            self.last_action_summary = "迟发旧应答 #%d 已进入链路 — %s" % (f.seq, ending)
            self._log(self.last_action_summary, "release",
                      data={"held_id": held_id, "delivered_to": delivered_to})
            self._check_recovery()
            return self.snapshot()

    def discard_held(self, held_id: int) -> dict:
        """丢弃一份暂扣应答, 缩短等待。"""
        with self._lock:
            hp = self._take_held(held_id)
            if hp is None:
                return self.snapshot()
            self._log("丢弃暂扣的旧主应答 #%d(held_id=%d), 它永远不会再污染 MAC 表",
                      "drop", text_args=(hp.frame.seq, held_id),
                      data={"held_id": held_id})
            self.last_action_summary = "已丢弃旧应答 #%d" % hp.frame.seq
            self.last_trace = []
            self._check_recovery()
            return self.snapshot()

    def send_garp(self) -> dict:
        """新主 GW2 发送免费 ARP(以 vMAC 为源的通告帧), 驱动两台交换机重新学习。"""
        with self._lock:
            if not self.switched:
                self._log("尚未切主, 免费 ARP 仅由当前主在需要时发送; 操作忽略", "warn")
                return self.snapshot()
            garp = Frame(src=VIRTUAL_MAC, dst="FF:FF:FF:FF:FF:FF",
                         kind="garp", note="新主 GW2 的免费 ARP 通告")
            trace, _ = self._transport(garp, origin="GW2")
            self.last_trace = trace
            self.last_action_summary = "新主 GW2 发送免费 ARP, 两台交换机逐跳重新学习 vMAC 端口"
            self._log(self.last_action_summary, "garp")
            self._check_recovery()
            return self.snapshot()

    def age_tables(self) -> dict:
        """模拟 MAC 表老化: 清空两台交换机的全部动态表项。"""
        with self._lock:
            before = {sw: len(t) for sw, t in self.mac_tables.items()}
            self.mac_tables = {"SW1": {}, "SW2": {}}
            self._log("两台交换机 MAC 表老化清空(SW1 %d 条 / SW2 %d 条), 后续未知目的帧将重新泛洪学习",
                      "age", text_args=(before["SW1"], before["SW2"]))
            self.last_action_summary = "MAC 表已老化清空"
            self.last_trace = []
            self._check_recovery()
            return self.snapshot()

    # ---------------- 核心: 帧的逐跳传送 ----------------

    def _transport(self, frame: Frame, origin: str) -> tuple[list[dict], Optional[list]]:
        """
        从端点 origin 发出 frame, 逐交换机推进(拓扑为无环树, BFS 即可)。
        返回 (逐跳记录列表, 送达端点集合):
          - 有网关收到时返回网关名列表(可能两台同时收到, 由上层决定谁应答);
          - 否则返回收到帧的终端名列表; 谁都没收到时为 None。
        """
        trace: list[Hop] = []
        delivered: set[str] = set()

        # 找到 origin 直连的交换机和入端口
        first_switch = self._switch_of(origin)
        first_port = LINKS[first_switch][origin]
        # 队列元素: (交换机, 入端口, 帧, 已走过的"有向跳"集合)
        # 允许帧沿同一物理链路被对端交换机回送(回送后在本交换机按
        # "命中入端口 -> 丢弃"规则终止), 只禁止完全相同的有向跳重复, 杜绝无限环路。
        first_hop = (first_switch, first_port)
        queue: list[tuple[str, int, Frame, set]] = [
            (first_switch, first_port, frame, {first_hop})]
        max_hops = 8  # 拓扑仅两台交换机, 8 跳足够覆盖回送并兜底防环

        while queue and len(trace) < max_hops:
            sw, in_port, fr, used_directed = queue.pop(0)
            hop = self._switch_process(sw, in_port, fr)
            trace.append(hop)
            for out_port in hop.out_ports:
                peer = PEER[sw][out_port]
                if peer in ALL_ENDPOINTS:
                    # 送达端点: 终端收下相关帧; 网关只收下发往 vMAC/自身的帧
                    if self._endpoint_accepts(peer, fr):
                        delivered.add(peer)
                else:
                    # 对端是另一台交换机: 从它朝向本交换机的端口进入。
                    # 有向跳以"(接收交换机, 入端口)"标识, 同一有向跳不重复, 杜绝环路。
                    peer_in = LINKS[peer][sw]
                    directed = (peer, peer_in)
                    if directed in used_directed:
                        continue
                    queue.append((peer, peer_in, fr,
                                  used_directed | {directed}))

        # GARP / 请求可能被多端点同时收到(泛洪); 返回全部收到帧的网关集合,
        # 由上层按"只有当前主应答"的规则决定谁来响应。
        gw_hits = [d for d in delivered if d in GATEWAYS]
        target = gw_hits if gw_hits else (next(iter(delivered), None))
        return [h.__dict__ for h in trace], target

    def _switch_process(self, switch: str, in_port: int, frame: Frame) -> Hop:
        """一台交换机对一帧的完整处理: 先学习源, 再查目的, 命中转发/未命中泛洪。"""
        table = self.mac_tables[switch]
        learned = None

        # 1) 源 MAC 学习(刷新)
        if frame.src != "FF:FF:FF:FF:FF:FF":
            via = PEER[switch][in_port]
            origin = self._origin_label(frame, via)
            entry = {"mac": frame.src, "port": in_port, "via": via,
                     "origin": origin, "age": 0}
            old = table.get(frame.src)
            table[frame.src] = entry
            learned = entry
            flipped = old is not None and old["port"] != in_port
            learn_txt = "学习 %s -> 端口%d(经 %s)%s" % (
                frame.src, in_port, via, "【表项被改路!】" if flipped else "")
        else:
            learn_txt = "广播源地址, 不学习"

        # 2) 目的 MAC 查表
        out_ports, hit, flooded, dropped = [], None, False, False
        if frame.dst == "FF:FF:FF:FF:FF:FF":
            flooded = True
            out_ports = [p for p in LINKS[switch].values() if p != in_port]
            lookup_txt = "广播帧, 向其余所有端口泛洪"
        else:
            entry = table.get(frame.dst)
            if entry is None:
                flooded = True
                out_ports = [p for p in LINKS[switch].values() if p != in_port]
                lookup_txt = "目的 %s 未知, 泛洪" % frame.dst
            elif entry["port"] == in_port:
                dropped = True
                hit = entry["port"]
                lookup_txt = "目的 %s 命中端口%d, 但该端口正是入端口, 丢弃(不回送)" % (
                    frame.dst, entry["port"])
            else:
                hit = entry["port"]
                out_ports = [entry["port"]]
                lookup_txt = "目的 %s 命中端口%d(经 %s), 单播转发" % (
                    frame.dst, entry["port"], entry["via"])

        return Hop(switch=switch, in_port=in_port, learned=learned,
                   lookup_mac=frame.dst, hit=hit, flooded=flooded,
                   out_ports=out_ports, dropped=dropped,
                   detail="%s; %s" % (learn_txt, lookup_txt))

    # ---------------- 恢复判定 ----------------

    def _recovery_status(self) -> dict:
        """
        恢复三条件(切换后才有意义):
          1. 已切主且当前主为 GW2;
          2. SW1、SW2 的 vMAC 表项都指向 GW2 一侧(origin=new_master);
          3. 暂扣队列已清空 —— 旧应答要么发完且未改路, 要么被丢弃,
             不存在"还能把表项改回旧路"的在途旧报文。
        """
        cond_switch = self.switched and self.active == "GW2"
        pointing = {}
        for sw in ("SW1", "SW2"):
            e = self.mac_tables[sw].get(VIRTUAL_MAC)
            pointing[sw] = bool(e and e["origin"] == "new_master")
        cond_tables = all(pointing.values())
        cond_drained = len(self.held) == 0
        recovered = cond_switch and cond_tables and cond_drained

        if not cond_switch:
            msg = "未切换: 流量仍由原主 GW1 承载"
        elif not cond_tables:
            bad = [sw for sw, ok in pointing.items() if not ok]
            msg = "已切主, 但 %s 的 vMAC 表项仍指向旧路, 新请求无法到达 GW2" % "、".join(bad)
        elif not cond_drained:
            msg = "两台交换机已学到新主端口, 但仍有 %d 份旧应答暂扣未处理, 存在被改回旧路的风险" % len(self.held)
        else:
            msg = "已恢复: 两台交换机均经新主 GW2 转发, 且无旧应答可改路"
        return {
            "recovered": recovered,
            "cond_switch": cond_switch,
            "cond_tables": cond_tables,
            "cond_drained": cond_drained,
            "pointing": pointing,
            "msg": msg,
        }

    def _check_recovery(self):
        st = self._recovery_status()
        if st["recovered"] and not self._recover_logged:
            self._recover_logged = True
            self._log(st["msg"], "recover")
        elif not st["recovered"]:
            # 恢复后若又被旧应答毒化, 允许下次重新收敛时再次提示
            self._recover_logged = False

    # ---------------- 辅助 ----------------

    def _take_held(self, held_id: int) -> Optional[HeldPacket]:
        for i, hp in enumerate(self.held):
            if hp.held_id == held_id:
                return self.held.pop(i)
        self._log("暂扣队列中找不到 held_id=%d" % held_id, "warn")
        return None

    @staticmethod
    def _switch_of(endpoint: str) -> str:
        for sw, ports in LINKS.items():
            if endpoint in ports:
                return sw
        raise ValueError("端点 %s 不在拓扑中" % endpoint)

    @staticmethod
    def _name_of(mac: str) -> str:
        for name, m in ALL_ENDPOINTS.items():
            if m == mac:
                return name
        if mac == VIRTUAL_MAC:
            return "vMAC"
        if mac == "FF:FF:FF:FF:FF:FF":
            return "广播"
        return mac

    @staticmethod
    def _endpoint_accepts(endpoint: str, frame: Frame) -> bool:
        if endpoint in TERMINALS:
            # 终端: 收下发给自己的单播, 以及广播
            return frame.dst in (TERMINALS[endpoint], "FF:FF:FF:FF:FF:FF")
        # 网关: 收下 vMAC 单播(请求)、广播 GARP; 不给自己的帧不收
        return frame.dst in (VIRTUAL_MAC, "FF:FF:FF:FF:FF:FF", GATEWAYS[endpoint])

    def _origin_label(self, frame: Frame, via: str) -> str:
        """表项来源标签: 终端学习记 terminal; vMAC 学习按报文 provenance 区分新旧主。"""
        if frame.src == VIRTUAL_MAC:
            if frame.kind == "garp":
                return "new_master"
            return frame.provenance or ("old_master" if not self.switched else "new_master")
        return "terminal"

    def _log(self, text: str, kind: str, text_args=(), data: Optional[dict] = None):
        msg = text % text_args if text_args else text
        self.events.append(Event(len(self.events), msg, kind, data or {}))


# 全局单例 + 锁(Flask 多线程下保护状态)
_engine: Optional[SimEngine] = None
_engine_lock = threading.Lock()


def get_engine() -> SimEngine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = SimEngine()
    return _engine
